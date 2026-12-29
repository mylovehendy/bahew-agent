"""Tests for /v1/tools strict validation, ADK Skill upload/parse, MCP discover, and OpenAPI preview."""

from __future__ import annotations

import io
import json
import stat
from typing import Any
import uuid
import zipfile

import httpx
import pytest

from saas_agent.agent_runtime.mcp_skills import (
    SKILL_ARCHIVE_MAX_ENTRIES,
    build_skill_toolset,
    parse_skill_archive_bytes,
)
from saas_agent.domain.exceptions import DomainError


SAMPLE_SKILL_MD = """---
name: invoice-review
description: Review supplier invoices for tax IDs and totals.
license: MIT
---

# Steps
1. Verify invoice header.
2. Check tax number format.
"""

SAMPLE_OPENAPI_DICT: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "Orders API", "version": "1.2.0"},
    "servers": [{"url": "https://api.example.com"}],
    "paths": {
        "/orders/{order_id}": {
            "get": {
                "operationId": "get_order",
                "summary": "Fetch order details",
                "parameters": [
                    {
                        "name": "order_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {"200": {"description": "OK"}},
            }
        }
    },
}


def _make_zip(entries: list[tuple[str, bytes | str, int | None]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            if mode is not None:
                info.external_attr = mode << 16
            payload = data.encode("utf-8") if isinstance(data, str) else data
            zf.writestr(info, payload)
    return buf.getvalue()


def test_parse_skill_markdown_and_zip_packages_and_hydrate_to_adk() -> None:
    # 1. Plain SKILL.md
    md_parsed = parse_skill_archive_bytes(SAMPLE_SKILL_MD.encode("utf-8"), filename="SKILL.md")
    assert md_parsed["name"] == "invoice-review"
    assert md_parsed["suggested_slug"] == "invoice-review"
    assert md_parsed["license"] == "MIT"
    assert md_parsed["has_scripts"] is False
    assert md_parsed["warnings"] == []
    assert md_parsed["config"]["source"] == "markdown"

    # 2. Zip with single top-level directory, L3 resources, binary asset, macOS metadata
    zip_bytes = _make_zip(
        [
            ("__MACOSX/._SKILL.md", b"junk", None),
            ("invoice-review/.DS_Store", b"junk", None),
            ("invoice-review/SKILL.md", SAMPLE_SKILL_MD, None),
            ("invoice-review/references/rules.md", "# Tax Rules\nCheck VAT.", None),
            ("invoice-review/assets/template.json", '{"ok": true}', None),
            ("invoice-review/assets/logo.png", b"\x89PNG\r\n\x1a\n\x00\xff", None),
            ("invoice-review/scripts/verify.py", "print('verified')", None),
        ]
    )
    zip_parsed = parse_skill_archive_bytes(zip_bytes, filename="invoice-review.zip")
    assert zip_parsed["name"] == "invoice-review"
    assert zip_parsed["references"] == ["rules.md"]
    assert zip_parsed["assets"] == ["template.json"]
    assert zip_parsed["scripts"] == ["verify.py"]
    assert zip_parsed["has_scripts"] is True
    assert zip_parsed["skipped_binary_assets"] == ["assets/logo.png"]
    assert len(zip_parsed["warnings"]) == 2
    assert any("沙箱" in w for w in zip_parsed["warnings"])
    assert any("二进制" in w for w in zip_parsed["warnings"])

    # 3. Hydrates directly into native ADK SkillToolset without host filesystem
    toolset = build_skill_toolset([zip_parsed["config"]])
    assert toolset is not None

    # 4. Zip with root-level SKILL.md works too
    root_zip = _make_zip(
        [
            ("SKILL.md", SAMPLE_SKILL_MD, None),
            ("references/faq.md", "FAQ content", None),
        ]
    )
    root_parsed = parse_skill_archive_bytes(root_zip, filename="root.zip")
    assert root_parsed["references"] == ["faq.md"]


def test_parse_skill_archive_rejects_unsafe_and_invalid_zips() -> None:
    # Zip Slip
    slip_zip = _make_zip([("SKILL.md", SAMPLE_SKILL_MD, None), ("../evil.txt", "boom", None)])
    with pytest.raises(DomainError, match="不安全路径"):
        parse_skill_archive_bytes(slip_zip, filename="slip.zip")

    # Symlink member
    symlink_zip = _make_zip(
        [
            ("SKILL.md", SAMPLE_SKILL_MD, None),
            ("references/link.md", "/etc/passwd", stat.S_IFLNK | 0o777),
        ]
    )
    with pytest.raises(DomainError, match="符号链接"):
        parse_skill_archive_bytes(symlink_zip, filename="link.zip")

    # Missing SKILL.md
    no_manifest = _make_zip([("README.md", "hello", None)])
    with pytest.raises(DomainError, match="未找到 SKILL.md"):
        parse_skill_archive_bytes(no_manifest, filename="empty.zip")

    # Multiple SKILL.md manifests
    multi_manifest = _make_zip(
        [("a/SKILL.md", SAMPLE_SKILL_MD, None), ("b/SKILL.md", SAMPLE_SKILL_MD, None)]
    )
    with pytest.raises(DomainError, match="多个 SKILL.md"):
        parse_skill_archive_bytes(multi_manifest, filename="multi.zip")

    # Too many entries
    many_entries = [("SKILL.md", SAMPLE_SKILL_MD, None)] + [
        (f"references/f{i}.md", "x", None) for i in range(SKILL_ARCHIVE_MAX_ENTRIES + 5)
    ]
    with pytest.raises(DomainError, match="文件数量过多"):
        parse_skill_archive_bytes(_make_zip(many_entries), filename="many.zip")

    # Invalid frontmatter
    with pytest.raises(DomainError):
        parse_skill_archive_bytes(b"No frontmatter here", filename="SKILL.md")

    # Oversized archive decompressed budget
    big_zip = _make_zip([("SKILL.md", SAMPLE_SKILL_MD, None), ("references/big.txt", "a" * 2048, None)])
    with pytest.raises(DomainError, match="超过限制"):
        parse_skill_archive_bytes(big_zip, filename="big.zip", max_uncompressed_bytes=512)


@pytest.mark.asyncio
async def test_tools_write_time_validation_and_tenant_isolation(app_client) -> None:
    _app, client = app_client
    boot_a = (
        await client.post("/v1/apps", json={"slug": f"ts-a-{uuid.uuid4().hex[:6]}", "name": "Tools Studio A"})
    ).json()
    boot_b = (
        await client.post("/v1/apps", json={"slug": f"ts-b-{uuid.uuid4().hex[:6]}", "name": "Tools Studio B"})
    ).json()
    ha = {"X-API-Key": boot_a["api_key"]}
    hb = {"X-API-Key": boot_b["api_key"]}

    # 1. Skill directory escapes rejected with 403 on POST and PATCH
    for bad_cfg in (
        {"source": "directory", "path": "secret-skill"},
        {"source": "skills_dir"},
        {"path": "/etc"},
        {"dir": "foo"},
        {"skill_dir": "bar"},
    ):
        resp = await client.post(
            "/v1/tools",
            headers=ha,
            json={"slug": f"bad-sk-{uuid.uuid4().hex[:6]}", "name": "Bad", "kind": "skill", "config": bad_cfg},
        )
        assert resp.status_code == 403, f"Expected 403 for {bad_cfg}, got {resp.status_code}: {resp.text}"

    # Valid skill upload (one-shot) works and is isolated to App A
    zip_bytes = _make_zip(
        [
            ("invoice-review/SKILL.md", SAMPLE_SKILL_MD, None),
            ("invoice-review/references/checklist.md", "- Check total", None),
        ]
    )
    upload_resp = await client.post(
        "/v1/tools/skills/upload",
        headers=ha,
        files={"file": ("invoice-review.zip", zip_bytes, "application/zip")},
    )
    assert upload_resp.status_code == 201, upload_resp.text
    uploaded = upload_resp.json()
    assert uploaded["slug"] == "invoice-review"
    assert uploaded["kind"] == "skill"
    skill_id = uploaded["id"]

    # App B cannot see App A's uploaded skill
    assert (await client.get(f"/v1/tools/{skill_id}", headers=hb)).status_code == 404
    assert (await client.get("/v1/tools", headers=hb)).json() == []

    # PATCH trying to switch uploaded skill to directory escape returns 403
    patch_bad = await client.patch(
        f"/v1/tools/{skill_id}",
        headers=ha,
        json={"config": {"source": "directory", "path": "other"}},
    )
    assert patch_bad.status_code == 403, patch_bad.text

    # /skills/parse previews without persisting
    parse_resp = await client.post(
        "/v1/tools/skills/parse",
        headers=ha,
        files={"file": ("SKILL.md", SAMPLE_SKILL_MD.encode("utf-8"), "text/markdown")},
    )
    assert parse_resp.status_code == 200, parse_resp.text
    assert parse_resp.json()["suggested_slug"] == "invoice-review"

    # 2. MCP validation: stdio -> 403, missing url -> 400
    assert (
        await client.post(
            "/v1/tools",
            headers=ha,
            json={"slug": "stdio-mcp", "name": "Stdio", "kind": "mcp_server", "config": {"transport": "stdio", "command": "npx"}},
        )
    ).status_code == 403
    assert (
        await client.post(
            "/v1/tools",
            headers=ha,
            json={"slug": "empty-mcp", "name": "Empty", "kind": "mcp_server", "config": {"url": ""}},
        )
    ).status_code == 400

    # 3. OpenAPI validation: YAML SSRF -> 403, malformed -> 400, valid -> 201
    ssrf_yaml = """
openapi: 3.0.3
info:
  title: Bad
  version: "1.0"
servers:
  - url: http://169.254.169.254/latest
paths:
  /meta:
    get:
      operationId: get_meta
      responses:
        "200":
          description: OK
"""
    assert (
        await client.post(
            "/v1/tools",
            headers=ha,
            json={"slug": "bad-oa-ssrf", "name": "Bad OA", "kind": "openapi", "config": {"spec_str": ssrf_yaml, "spec_str_type": "yaml"}},
        )
    ).status_code == 403

    assert (
        await client.post(
            "/v1/tools",
            headers=ha,
            json={"slug": "bad-oa-empty", "name": "Bad OA", "kind": "openapi", "config": {"spec_str": "{not json", "spec_str_type": "json"}},
        )
    ).status_code == 400

    valid_oa = await client.post(
        "/v1/tools",
        headers=ha,
        json={"slug": "orders-api", "name": "Orders API", "kind": "openapi", "config": {"spec_dict": SAMPLE_OPENAPI_DICT}},
    )
    assert valid_oa.status_code == 201, valid_oa.text

    # 4. Builtin validation: unknown -> 400, valid -> 201
    assert (
        await client.post(
            "/v1/tools",
            headers=ha,
            json={"slug": "unknown-bi", "name": "Unknown", "kind": "builtin", "config": {"tool_name": "no_such_tool"}},
        )
    ).status_code == 400
    assert (
        await client.post(
            "/v1/tools",
            headers=ha,
            json={"slug": "valid-bi", "name": "Math", "kind": "builtin", "config": {"tool_name": "calculate_math"}},
        )
    ).status_code == 201


@pytest.mark.asyncio
async def test_mcp_discover_and_openapi_preview_endpoints(app_client, monkeypatch) -> None:
    _app, client = app_client
    boot = (
        await client.post("/v1/apps", json={"slug": f"disc-{uuid.uuid4().hex[:6]}", "name": "Discover App"})
    ).json()
    headers = {"X-API-Key": boot["api_key"]}

    # MCP discover SSRF blocked with 403
    ssrf_resp = await client.post(
        "/v1/tools/mcp/discover",
        headers=headers,
        json={"url": "http://127.0.0.1:9000/mcp"},
    )
    assert ssrf_resp.status_code == 403

    # MCP discover success (mocked toolset)
    class _FakeTool:
        def __init__(self, name: str, description: str) -> None:
            self.name = name
            self.description = description

    class _FakeToolset:
        def __init__(self, tools: list[_FakeTool], boom: Exception | None = None) -> None:
            self._tools = tools
            self._boom = boom
            self.closed = False

        async def get_tools(self) -> list[_FakeTool]:
            if self._boom is not None:
                raise self._boom
            return self._tools

        async def close(self) -> None:
            self.closed = True

    import saas_agent.api_gateway.routers.tools as tools_router

    holder: dict[str, _FakeToolset] = {}

    def _fake_ok(*_args, **_kwargs):
        ts = _FakeToolset([_FakeTool("search_issues", "Search GitHub issues")])
        holder["ok"] = ts
        return ts

    monkeypatch.setattr(tools_router, "build_mcp_toolset", _fake_ok)
    ok_resp = await client.post(
        "/v1/tools/mcp/discover",
        headers=headers,
        json={"url": "https://example.com/mcp"},
    )
    assert ok_resp.status_code == 200, ok_resp.text
    ok_body = ok_resp.json()
    assert ok_body["ok"] is True
    assert ok_body["tools"] == [{"name": "search_issues", "description": "Search GitHub issues"}]
    assert holder["ok"].closed is True

    # MCP discover connection error returns ok=false with HTTP 200
    def _fake_err(*_args, **_kwargs):
        ts = _FakeToolset([], boom=RuntimeError("Connection refused"))
        holder["err"] = ts
        return ts

    monkeypatch.setattr(tools_router, "build_mcp_toolset", _fake_err)
    err_resp = await client.post(
        "/v1/tools/mcp/discover",
        headers=headers,
        json={"url": "https://example.com/mcp"},
    )
    assert err_resp.status_code == 200
    err_body = err_resp.json()
    assert err_body["ok"] is False
    assert "Connection refused" in (err_body["error"] or "")
    assert holder["err"].closed is True

    # OpenAPI preview JSON
    oa_json_resp = await client.post(
        "/v1/tools/openapi/preview",
        headers=headers,
        json={"spec_dict": SAMPLE_OPENAPI_DICT},
    )
    assert oa_json_resp.status_code == 200, oa_json_resp.text
    oa_body = oa_json_resp.json()
    assert oa_body["title"] == "Orders API"
    assert oa_body["servers"] == ["https://api.example.com"]
    assert len(oa_body["tools"]) == 1
    assert "get_order" in oa_body["tools"][0]["name"]

    # OpenAPI preview SSRF spec_url blocked with 403
    assert (
        await client.post(
            "/v1/tools/openapi/preview",
            headers=headers,
            json={"spec_url": "http://169.254.169.254/openapi.json"},
        )
    ).status_code == 403

    # OpenAPI preview spec_url fetch (mocked httpx.AsyncClient)
    class _FakeStreamCtx:
        def __init__(self, body: bytes) -> None:
            self.status_code = 200
            self.headers = {"content-type": "application/json"}
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def aiter_bytes(self):
            yield self._body

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def stream(self, _method: str, _url: str, headers=None):
            return _FakeStreamCtx(json.dumps(SAMPLE_OPENAPI_DICT).encode("utf-8"))

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    url_resp = await client.post(
        "/v1/tools/openapi/preview",
        headers=headers,
        json={"spec_url": "https://example.com/openapi.json"},
    )
    assert url_resp.status_code == 200, url_resp.text
    assert url_resp.json()["title"] == "Orders API"


@pytest.mark.asyncio
async def test_builtin_skills_picker_copy_reference_and_app_postgres_skill_registry(
    app_client,
) -> None:
    from pathlib import Path

    from saas_agent.agent_runtime.mcp_skills import (
        AppPostgresSkillRegistry,
        build_skill_toolset,
    )
    from saas_agent.config import Settings
    from saas_agent.domain.models import AgentModel

    app, client = app_client
    repo_skills_dir = Path(__file__).resolve().parents[2] / "skills"
    assert (repo_skills_dir / "imagegen" / "SKILL.md").is_file()
    orig_skills_dir = app.state.settings.skills_dir
    app.state.settings.skills_dir = str(repo_skills_dir)

    try:
        boot_a = (
            await client.post(
                "/v1/apps",
                json={"slug": f"reg-a-{uuid.uuid4().hex[:6]}", "name": "Registry A"},
            )
        ).json()
        boot_b = (
            await client.post(
                "/v1/apps",
                json={"slug": f"reg-b-{uuid.uuid4().hex[:6]}", "name": "Registry B"},
            )
        ).json()
        ha = {"X-API-Key": boot_a["api_key"]}
        hb = {"X-API-Key": boot_b["api_key"]}
        app_a_id = uuid.UUID(boot_a["app_id"])

        # 1. Builtin skill catalog lists imagegen without exposing filesystem paths
        catalog_resp = await client.get("/v1/tools/skills/builtin", headers=ha)
        assert catalog_resp.status_code == 200, catalog_resp.text
        catalog = catalog_resp.json()
        assert any(item["name"] == "imagegen" for item in catalog)
        assert str(repo_skills_dir) not in catalog_resp.text

        # 2. Export builtin skill for copy & customize
        copy_resp = await client.get("/v1/tools/skills/builtin/imagegen", headers=ha)
        assert copy_resp.status_code == 200, copy_resp.text
        copied = copy_resp.json()
        assert copied["name"] == "imagegen"
        assert "prompting.md" in copied["references"]
        assert "sample-prompts.md" in copied["references"]
        assert copied["config"]["source"] == "markdown"

        # Invalid/traversal builtin names rejected
        assert (
            await client.get("/v1/tools/skills/builtin/nonexistent-skill", headers=ha)
        ).status_code == 400
        assert (
            await client.get("/v1/tools/skills/builtin/bad..name", headers=ha)
        ).status_code == 403

        # 3. Direct reference to builtin skill allowed, traversal/unknown rejected
        ref_resp = await client.post(
            "/v1/tools",
            headers=ha,
            json={
                "slug": "platform-imagegen",
                "name": "Platform ImageGen",
                "kind": "skill",
                "config": {"source": "builtin_skill", "builtin_name": "imagegen"},
            },
        )
        assert ref_resp.status_code == 201, ref_resp.text
        assert (
            await client.post(
                "/v1/tools",
                headers=ha,
                json={
                    "slug": "bad-ref-trav",
                    "name": "Bad Ref",
                    "kind": "skill",
                    "config": {"source": "builtin_skill", "builtin_name": "../secret"},
                },
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/tools",
                headers=ha,
                json={
                    "slug": "bad-ref-unk",
                    "name": "Unknown Ref",
                    "kind": "skill",
                    "config": {"source": "builtin_skill", "builtin_name": "does-not-exist"},
                },
            )
        ).status_code == 400

        # Direct reference hydrates cleanly into ADK SkillToolset
        ref_ts = build_skill_toolset(
            [ref_resp.json()["config"]],
            settings=app.state.settings,
        )
        assert ref_ts is not None

        # 4. Seed App A (Chinese + English skills) & App B (isolated skill)
        invoice_md = (
            "---\n"
            "name: invoice-audit\n"
            "description: 财务发票审核规范，核对增值税税号、发票抬头与报销金额。\n"
            "---\n\n"
            "1. 检查发票代码与号码。\n2. 核对税号与金额一致。\n"
        )
        refund_md = (
            "---\n"
            "name: refund-policy\n"
            "description: Customer refund and return workflow for e-commerce orders.\n"
            "---\n\n"
            "Verify order age is within 30 days before issuing refund.\n"
        )
        secret_b_md = (
            "---\n"
            "name: app-b-secret-skill\n"
            "description: 财务发票审核私有规范（仅 App B 可见）\n"
            "---\n\n"
            "Secret instructions for App B.\n"
        )
        for hdrs, slug, md in (
            (ha, "invoice-audit", invoice_md),
            (ha, "refund-policy", refund_md),
            (hb, "app-b-secret-skill", secret_b_md),
        ):
            resp = await client.post(
                "/v1/tools",
                headers=hdrs,
                json={
                    "slug": slug,
                    "name": slug,
                    "kind": "skill",
                    "config": {"source": "markdown", "markdown": md},
                },
            )
            assert resp.status_code == 201, resp.text

        # 5. AppPostgresSkillRegistry search & RLS isolation
        reg_only_app = AppPostgresSkillRegistry(
            app_id=app_a_id,
            db_manager=app.state.db_manager,
            settings=app.state.settings,
            include_builtin_skills=False,
        )
        zh_hits = await reg_only_app.search_skills(query="发票审核")
        assert [h.name for h in zh_hits] == ["invoice-audit"]
        assert all(h.name != "app-b-secret-skill" for h in zh_hits)

        en_hits = await reg_only_app.search_skills(query="refund")
        assert [h.name for h in en_hits] == ["refund-policy"]

        # App B skill cannot be fetched by App A registry
        with pytest.raises(KeyError):
            await reg_only_app.get_skill(name="app-b-secret-skill")

        fetched_inv = await reg_only_app.get_skill(name="invoice-audit")
        assert "检查发票代码" in fetched_inv.instructions

        # include_builtin_skills=False omits unreferenced builtin when searching in a clean dir;
        # verify include_builtin_skills toggle explicitly using a separate app B (no imagegen ref).
        app_b_id = uuid.UUID(boot_b["app_id"])
        reg_b_no_builtin = AppPostgresSkillRegistry(
            app_id=app_b_id,
            db_manager=app.state.db_manager,
            settings=app.state.settings,
            include_builtin_skills=False,
        )
        assert await reg_b_no_builtin.search_skills(query="imagegen") == []

        reg_b_with_builtin = AppPostgresSkillRegistry(
            app_id=app_b_id,
            db_manager=app.state.db_manager,
            settings=app.state.settings,
            include_builtin_skills=True,
        )
        bi_hits = await reg_b_with_builtin.search_skills(query="imagegen")
        assert any(h.name == "imagegen" for h in bi_hits)

        # 6. ADK SkillToolset wired via registry exposes search_skills + load_skill
        dyn_ts = build_skill_toolset(
            [],
            settings=app.state.settings,
            registry={"type": "app_postgres", "max_results": 5},
            app_id=app_a_id,
            db_manager=app.state.db_manager,
        )
        assert dyn_ts is not None
        dyn_tool_names = [t.name for t in await dyn_ts.get_tools()]
        assert "search_skills" in dyn_tool_names
        assert "load_skill" in dyn_tool_names

        # 7. ADKRunnerAdapter builds an Agent with config.skill_registry={"type": "app_postgres"}
        agent_model = AgentModel(
            id=uuid.uuid4(),
            app_id=app_a_id,
            slug="dyn-skill-bot",
            name="Dynamic Skill Bot",
            template_type="llm_assistant",
            system_instruction="Use search_skills to discover relevant skills.",
            model_provider="openai",
            model_name="gpt-4o-mini",
            temperature=0.0,
            enabled_tools=[],
            mcp_servers=[],
            skills=[],
            plugins=[],
            memory_enabled=False,
            config={"skill_registry": {"type": "app_postgres", "include_builtin_skills": True}},
        )
        from saas_agent.agent_runtime.session_adapter import format_adk_app_name

        adk_app = app.state.runner_adapter.build_resumable_adk_app(
            app_name=format_adk_app_name(app_a_id, agent_model.id),
            agent_model=agent_model,
            api_key="sk-test-dummy",
        )
        root_tools = adk_app.root_agent.tools or []
        from google.adk.tools.skill_toolset import SkillToolset

        skill_toolsets = [t for t in root_tools if isinstance(t, SkillToolset)]
        assert len(skill_toolsets) == 1
        built_names = [t.name for t in await skill_toolsets[0].get_tools()]
        assert "search_skills" in built_names
        assert "load_skill" in built_names
    finally:
        app.state.settings.skills_dir = orig_skills_dir
        _ = Settings
