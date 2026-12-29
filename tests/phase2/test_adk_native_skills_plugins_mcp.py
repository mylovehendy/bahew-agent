"""Tests for Native Google ADK Skills, Plugins, and MCP Integrations."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys

from ag_ui.core import EventType
from asgi_lifespan import LifespanManager
from google.adk.plugins import (
    BasePlugin,
    ContextFilterPlugin,
    GlobalInstructionPlugin,
    LoggingPlugin,
    ReflectAndRetryToolPlugin,
)
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import (
    SseConnectionParams,
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from google.adk.tools.skill_toolset import SkillToolset
import httpx
import pytest
from sqlalchemy import text

from saas_agent.agent_runtime.mcp_skills import (
    build_mcp_toolset,
    build_skill_toolset,
    resolve_skills_and_mcp_tools,
)
from saas_agent.agent_runtime.plugins import (
    AppToolPolicyPlugin,
    UsageMeteringPlugin,
    resolve_plugins,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import BusinessBase
from saas_agent.main import create_app
from tests.conftest import parse_sse_frames


def test_native_mcp_toolset_transports_and_stdio_guard() -> None:
    """Verify McpToolset selects StreamableHTTP, SSE, and gates Stdio behind allow_stdio_mcp_servers."""
    http_ts = build_mcp_toolset({"name": "http-srv", "url": "https://mcp.example.com/mcp"})
    assert isinstance(http_ts, McpToolset)
    assert isinstance(http_ts._connection_params, StreamableHTTPConnectionParams)

    sse_ts = build_mcp_toolset({"name": "sse-srv", "url": "https://mcp.example.com/sse"})
    assert isinstance(sse_ts, McpToolset)
    assert isinstance(sse_ts._connection_params, SseConnectionParams)

    with pytest.raises(PermissionDeniedError):
        build_mcp_toolset(
            {"name": "local-stdio", "transport": "stdio", "command": "python", "args": ["-V"]},
            allow_stdio=False,
        )

    stdio_ts = build_mcp_toolset(
        {"name": "local-stdio", "transport": "stdio", "command": "python", "args": ["-V"]},
        allow_stdio=True,
    )
    assert isinstance(stdio_ts._connection_params, StdioConnectionParams)


@pytest.mark.asyncio
async def test_native_skill_toolset_dir_and_traversal_guard(tmp_path: Path) -> None:
    """Verify native ADK SkillToolset loads SKILL.md directories and blocks path traversal."""
    skill_dir = tmp_path / "invoice-reviewer"
    refs_dir = skill_dir / "references"
    refs_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: invoice-reviewer\n"
        "description: Review vendor invoices for tax compliance.\n"
        "---\n\n"
        "Always check VAT ID and line item totals.\n",
        encoding="utf-8",
    )
    (refs_dir / "tax_rules.md").write_text("Standard VAT rate is 13%.", encoding="utf-8")

    cfg = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
        redis_url="redis://127.0.0.1:6379/1",
        skills_dir=str(tmp_path),
    )

    ts = build_skill_toolset(
        [
            {"source": "directory", "path": "invoice-reviewer"},
            {
                "name": "sql_auditor",
                "description": "Audit SQL queries",
                "instructions": "Verify WHERE tenant_id = ?",
            },
        ],
        settings=cfg,
    )
    assert isinstance(ts, SkillToolset)
    tools = await ts.get_tools()
    tool_names = {t.name for t in tools}
    assert {"list_skills", "load_skill", "load_skill_resource"}.issubset(tool_names)

    with pytest.raises(PermissionDeniedError):
        build_skill_toolset([{"source": "directory", "path": "../outside"}], settings=cfg)

    with pytest.raises(PermissionDeniedError):
        build_skill_toolset(
            [{"source": "directory", "path": "invoice-reviewer"}],
            settings=Settings(
                database_url=cfg.database_url,
                redis_url=cfg.redis_url,
                skills_dir=None,
            ),
        )


def test_native_plugin_registry_resolution() -> None:
    """Verify ADK built-in and platform BasePlugin resolution and deduplication."""
    plugins = resolve_plugins(
        [
            "logging",
            {"type": "context_filter", "num_invocations_to_keep": 4},
            {"type": "global_instruction", "global_instruction": "Be concise."},
            {"type": "reflect_retry_tool", "max_retries": 2},
            {"type": "app_tool_policy", "blocked_tools": ["calculate_math"]},
            "logging",  # duplicate name should be deduplicated cleanly
        ],
        extra_plugins=[UsageMeteringPlugin()],
    )
    assert len(plugins) == 6
    assert all(isinstance(p, BasePlugin) for p in plugins)
    assert isinstance(plugins[0], UsageMeteringPlugin)
    assert isinstance(plugins[1], LoggingPlugin)
    assert isinstance(plugins[2], ContextFilterPlugin)
    assert isinstance(plugins[3], GlobalInstructionPlugin)
    assert isinstance(plugins[4], ReflectAndRetryToolPlugin)
    assert isinstance(plugins[5], AppToolPolicyPlugin)


@pytest.mark.asyncio
async def test_e2e_native_skills_plugins_and_stdio_mcp_over_agui(
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    """End-to-end test via FastAPI + ADK App(plugins=...) + SkillToolset + real FastMCP stdio server."""
    # 1. Prepare a real SKILL.md directory
    skill_dir = tmp_path / "skills" / "compliance-guide"
    refs_dir = skill_dir / "references"
    refs_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: compliance-guide\n"
        "description: Multi-tenant compliance checklist.\n"
        "---\n\n"
        "Step 1: Verify tenant isolation.",
        encoding="utf-8",
    )
    (refs_dir / "checklist.txt").write_text("Rule #1: Never cross tenant boundaries.", encoding="utf-8")

    # 2. Prepare a tiny real FastMCP stdio server script (supports mcp 2.x MCPServer & 1.x FastMCP)
    mcp_script = tmp_path / "echo_mcp_server.py"
    mcp_script.write_text(
        "try:\n"
        "    from mcp.server.mcpserver import MCPServer\n"
        "except ImportError:\n"
        "    from mcp.server.fastmcp import FastMCP as MCPServer\n"
        "mcp = MCPServer('test-echo')\n"
        "@mcp.tool()\n"
        "def echo_reverse(text: str) -> str:\n"
        "    return text[::-1]\n"
        "if __name__ == '__main__':\n"
        "    mcp.run(transport='stdio')\n",
        encoding="utf-8",
    )

    custom_settings = test_settings.model_copy(
        update={
            "skills_dir": str(tmp_path / "skills"),
            "allow_stdio_mcp_servers": True,
        }
    )

    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(custom_settings)
    async with LifespanManager(app):
        db_manager = app.state.db_manager
        await app.state.redis_manager.client.flushdb()
        async with db_manager.engine.begin() as conn:
            await conn.run_sync(BusinessBase.metadata.create_all)
            await conn.execute(
                text("ALTER TABLE agents ADD COLUMN IF NOT EXISTS plugins JSONB NOT NULL DEFAULT '[]'::jsonb")
            )
            await conn.execute(text("TRUNCATE TABLE apps CASCADE"))

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Platform-Admin-Key": app.state.settings.platform_admin_api_key or ""},
        ) as client:
            t = (
                await client.post("/v1/apps", json={"slug": "native-adk", "name": "Native ADK"})
            ).json()
            headers = {"Authorization": f"Bearer {t['access_token']}"}

            agent_resp = await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": "native-agent",
                    "name": "Native ADK Agent",
                    "enabled_tools": ["get_current_time", "calculate_math"],
                    "skills": [{"source": "directory", "path": "compliance-guide"}],
                    "mcp_servers": [
                        {
                            "name": "echo-mcp",
                            "transport": "stdio",
                            "command": sys.executable,
                            "args": [str(mcp_script)],
                        }
                    ],
                    "plugins": [
                        "logging",
                        {"type": "app_tool_policy", "blocked_tools": ["calculate_math"]},
                    ],
                },
            )
            assert agent_resp.status_code == 201
            agent = agent_resp.json()
            assert len(agent["plugins"]) == 2

            conv = (
                await client.post(
                    "/v1/conversations",
                    headers=headers,
                    json={"agent_id": agent["id"]},
                )
            ).json()

            # A. Invoke native SkillToolset `load_skill`
            r_skill = await client.post(
                f"/v1/conversations/{conv['id']}/runs?stream=true",
                headers=headers,
                json={"message": '[CALL_TOOL: load_skill | {"skill_name": "compliance-guide"}]'},
            )
            assert r_skill.status_code == 200
            skill_frames = parse_sse_frames(r_skill.text)
            skill_results = [
                f["data"]
                for f in skill_frames
                if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
            ]
            assert any("Verify tenant isolation" in str(r.get("content", "")) for r in skill_results)

            # B. Invoke real MCP server tool via native McpToolset
            r_mcp = await client.post(
                f"/v1/conversations/{conv['id']}/runs?stream=true",
                headers=headers,
                json={"message": '[CALL_TOOL: echo_reverse | {"text": "ADK_MCP"}]'},
            )
            assert r_mcp.status_code == 200
            mcp_frames = parse_sse_frames(r_mcp.text)
            mcp_results = [
                f["data"]
                for f in mcp_frames
                if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
            ]
            assert any("PCM_KDA" in str(r.get("content", "")) for r in mcp_results)

            # C. Verify AppToolPolicyPlugin blocks `calculate_math` at the ADK Plugin layer
            r_blocked = await client.post(
                f"/v1/conversations/{conv['id']}/runs?stream=true",
                headers=headers,
                json={"message": "[CALL_MATH: 2 + 2]"},
            )
            assert r_blocked.status_code == 200
            blocked_frames = parse_sse_frames(r_blocked.text)
            blocked_results = [
                f["data"]
                for f in blocked_frames
                if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
            ]
            assert any("TOOL_PERMISSION_DENIED" in str(r.get("content", "")) for r in blocked_results)

            # D. Verify UsageMeteringPlugin captured real usage_metadata tokens
            for _ in range(20):
                usage_summary = (await client.get("/v1/usage/summary", headers=headers)).json()
                if usage_summary["total_billed_runs"] >= 3:
                    break
                await asyncio.sleep(0.05)

            usage_summary = (await client.get("/v1/usage/summary", headers=headers)).json()
            assert usage_summary["total_billed_runs"] >= 3
            assert usage_summary["total_tokens"] > 0

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None


@pytest.mark.asyncio
async def test_project_example_skill_l1_l2_l3_and_execution(
    test_settings: Settings,
) -> None:
    """Verify the repository's `skills/example-skill` L1/L2/L3 package and end-to-end ADK SkillToolset flow."""
    from google.adk.skills import load_skill_from_dir

    from saas_agent.agent_runtime.builtin_tools import resolve_builtin_tools

    repo_root = Path(__file__).resolve().parents[2]
    skills_root = repo_root / "skills"
    example_skill_dir = skills_root / "example-skill"
    assert example_skill_dir.is_dir(), f"Missing repository example skill directory: {example_skill_dir}"

    # 1. Verify ADK native load_skill_from_dir validation and L1/L2/L3 contents
    skill = load_skill_from_dir(example_skill_dir)
    assert skill.name == "example-skill"
    assert skill.frontmatter.description
    assert skill.frontmatter.metadata.get("adk_additional_tools") == ["get_current_time"]
    assert "references/REFERENCE.md" in skill.instructions
    assert "REFERENCE.md" in skill.resources.references
    assert "FORMS.md" in skill.resources.references
    assert "report_template.md" in skill.resources.assets
    assert "check_readiness.py" in skill.resources.scripts

    # 2. Safe default (allow_skill_script_execution=False): code_executor must be None and
    #    SkillToolset hides run_skill_script when queried with an agent having code_executor=None
    safe_settings = test_settings.model_copy(
        update={
            "skills_dir": str(skills_root),
            "allow_skill_script_execution": False,
        }
    )
    safe_ts = build_skill_toolset(
        [{"source": "directory", "path": "example-skill"}],
        settings=safe_settings,
        additional_tools=resolve_builtin_tools(["get_current_time"]),
    )
    assert isinstance(safe_ts, SkillToolset)
    assert safe_ts._code_executor is None
    safe_tool_names_no_ctx = {t.name for t in await safe_ts.get_tools()}
    assert {"list_skills", "load_skill", "load_skill_resource"}.issubset(safe_tool_names_no_ctx)

    from types import SimpleNamespace

    fake_ctx = SimpleNamespace(
        _invocation_context=SimpleNamespace(agent=SimpleNamespace(code_executor=None)),
        state={},
        agent_name="safe_agent",
        invocation_id="inv_safe",
    )
    safe_tool_names = {t.name for t in await safe_ts.get_tools(readonly_context=fake_ctx)}
    assert {"list_skills", "load_skill", "load_skill_resource"}.issubset(safe_tool_names)
    assert "run_skill_script" not in safe_tool_names

    # 3. End-to-end via FastAPI + ADKRunnerAdapter with script execution enabled
    exec_settings = test_settings.model_copy(
        update={
            "skills_dir": str(skills_root),
            "allow_skill_script_execution": True,
            "skill_code_executor": "unsafe_local",
        }
    )

    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None

    app = create_app(exec_settings)
    async with LifespanManager(app):
        db_manager = app.state.db_manager
        await app.state.redis_manager.client.flushdb()
        async with db_manager.engine.begin() as conn:
            await conn.run_sync(BusinessBase.metadata.create_all)
            await conn.execute(text("TRUNCATE TABLE apps CASCADE"))

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Platform-Admin-Key": app.state.settings.platform_admin_api_key or ""},
        ) as client:
            t = (
                await client.post("/v1/apps", json={"slug": "ex-skill-t", "name": "Example Skill Tenant"})
            ).json()
            headers = {"Authorization": f"Bearer {t['access_token']}"}

            agent_resp = await client.post(
                "/v1/agents",
                headers=headers,
                json={
                    "slug": "example-skill-agent",
                    "name": "Example Skill Agent",
                    "enabled_tools": [],
                    "skills": [{"source": "directory", "path": "example-skill"}],
                    "config": {
                        "skill_additional_tools": ["get_current_time"],
                    },
                },
            )
            assert agent_resp.status_code == 201, agent_resp.text
            agent = agent_resp.json()

            conv = (
                await client.post(
                    "/v1/conversations",
                    headers=headers,
                    json={"agent_id": agent["id"]},
                )
            ).json()

            async def _run_tool_prompt(prompt: str) -> list[dict]:
                resp = await client.post(
                    f"/v1/conversations/{conv['id']}/runs?stream=true",
                    headers=headers,
                    json={"message": prompt},
                )
                assert resp.status_code == 200, resp.text
                return [
                    f["data"]
                    for f in parse_sse_frames(resp.text)
                    if f["data"]["type"] == EventType.TOOL_CALL_RESULT.value
                ]

            # A. L1 discovery: list_skills
            listed = await _run_tool_prompt("[CALL_TOOL: list_skills | {}]")
            assert any("example-skill" in str(r.get("content", "")) for r in listed), listed

            # B. L2 activation: load_skill (also activates adk_additional_tools: get_current_time)
            loaded = await _run_tool_prompt('[CALL_TOOL: load_skill | {"skill_name": "example-skill"}]')
            assert any("Service Readiness Example Skill" in str(r.get("content", "")) for r in loaded), loaded

            # C. Activated additional tool from metadata.adk_additional_tools
            time_res = await _run_tool_prompt('[CALL_TOOL: get_current_time | {"timezone_name": "UTC"}]')
            assert any("UTC" in str(r.get("content", "")) for r in time_res), time_res

            # D. L3 resources: references/ & assets/
            ref_res = await _run_tool_prompt(
                '[CALL_TOOL: load_skill_resource | {"skill_name": "example-skill", "file_path": "references/REFERENCE.md"}]'
            )
            assert any("Readiness Scoring Rubric" in str(r.get("content", "")) for r in ref_res), ref_res

            asset_res = await _run_tool_prompt(
                '[CALL_TOOL: load_skill_resource | {"skill_name": "example-skill", "file_path": "assets/report_template.md"}]'
            )
            assert any("Service Readiness Report" in str(r.get("content", "")) for r in asset_res), asset_res

            # E. L3 script execution: scripts/check_readiness.py
            script_res = await _run_tool_prompt(
                '[CALL_TOOL: run_skill_script | '
                '{"skill_name": "example-skill", "file_path": "scripts/check_readiness.py", '
                '"args": {"service": "billing-api", "passed": 9, "total": 10}}]'
            )
            assert any(
                "billing-api" in str(r.get("content", "")) and "READY" in str(r.get("content", ""))
                for r in script_res
            ), script_res

    AppStatus.should_exit = False
    AppStatus.should_exit_event = None
