"""Phase 3 tests: Container packaging, CI workflow, and documentation consistency."""

from __future__ import annotations

from pathlib import Path
import re

import yaml

from saas_agent.config import KNOWN_INSECURE_SECRETS
from saas_agent.domain.models import BusinessBase
from saas_agent.infra.database import ALL_RLS_TABLES

ROOT = Path(__file__).resolve().parents[2]


def test_dockerfile_is_production_hardened_and_single_source_of_truth() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY tests" not in dockerfile
    assert "pytest" not in dockerfile
    assert "USER saasagent" in dockerfile
    assert "COPY pyproject.toml /app/" in dockerfile
    assert 'pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" .' in dockerfile
    assert "alembic upgrade head" not in dockerfile

    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert "tests/" in dockerignore
    assert ".env.*" in dockerignore


def test_docker_compose_prod_and_dev_split_and_safe_defaults() -> None:
    prod_text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    prod = yaml.safe_load(prod_text)
    services = prod["services"]

    assert "migrate" in services
    assert services["migrate"]["command"] == ["alembic", "upgrade", "head"]
    assert services["migrate"]["restart"] == "no"

    server = services["saas-agent-server"]
    migrate = services["migrate"]
    assert server["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert "alembic_only" in str(server["environment"]["SAAS_AGENT_SCHEMA_INIT_MODE"])
    assert "production" in str(server["environment"]["SAAS_AGENT_ENVIRONMENT"])
    assert not server.get("volumes")

    for svc_name, svc in (("migrate", migrate), ("saas-agent-server", server)):
        env_map = svc["environment"]
        db_url = str(env_map["SAAS_AGENT_DATABASE_URL"])
        redis_url = str(env_map["SAAS_AGENT_REDIS_URL"])
        assert "${SAAS_AGENT_DATABASE_URL" not in db_url, f"{svc_name} must not inherit host SAAS_AGENT_DATABASE_URL"
        assert "${SAAS_AGENT_REDIS_URL" not in redis_url, f"{svc_name} must not inherit host SAAS_AGENT_REDIS_URL"
        assert "@postgres:5432/" in db_url
        assert "redis://redis:6379/0" in redis_url

    for secret in KNOWN_INSECURE_SECRETS:
        assert secret not in prod_text

    dev = yaml.safe_load((ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8"))
    dev_server = dev["services"]["saas-agent-server"]
    assert dev_server["environment"]["SAAS_AGENT_ENVIRONMENT"] == "development"
    assert any("./src:/app/src" in str(v) for v in dev_server["volumes"])


def test_github_ci_workflow_valid_and_covers_all_surfaces() -> None:
    wf_path = ROOT / ".github" / "workflows" / "ci.yml"
    assert wf_path.is_file()
    wf_text = wf_path.read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_text)
    jobs = wf["jobs"]

    assert {
        "backend",
        "typescript-sdk",
        "python-sdk",
        "swift-sdk",
        "android-sdk",
        "admin-ui",
        "docker-build",
    } <= set(jobs.keys())
    admin_steps = "\n".join(str(s.get("run", "")) for s in jobs["admin-ui"]["steps"])
    assert "npm test" in admin_steps
    assert "alembic heads" in wf_text
    assert "alembic upgrade head" in wf_text
    assert "ruff check src tests" in wf_text
    assert "pytest" in wf_text
    assert "node --test sdk/typescript/tests/*.test.ts" in wf_text
    assert "tsc --noEmit -p sdk/typescript/tsconfig.json" in wf_text
    assert "./gradlew :saas-agent-core:test :saas-agent-core:jar" in wf_text


def test_subsystem_docs_index_has_no_missing_pages_and_valid_links() -> None:
    index_path = ROOT / "docs" / "subsystems" / "README.md"
    index_text = index_path.read_text(encoding="utf-8")
    table_lines = [ln for ln in index_text.splitlines() if ln.startswith("|")]
    assert not any("尚未建立" in ln for ln in table_lines)

    for target in re.findall(r"\]\(([^)]+\.md)\)", index_text):
        if target.startswith(("http://", "https://", "#")):
            continue
        resolved = (index_path.parent / target).resolve()
        assert resolved.is_file(), f"Broken doc link in subsystems/README.md: {target}"


def test_architecture_and_data_docs_match_live_orm_and_rls_counts() -> None:
    orm_count = len(BusinessBase.metadata.tables)
    rls_count = len(ALL_RLS_TABLES)

    data_model = (ROOT / "docs" / "data" / "data-model.md").read_text(encoding="utf-8")
    app_iso = (ROOT / "docs" / "architecture" / "app-isolation.md").read_text(encoding="utf-8")
    apps_rls = (ROOT / "docs" / "subsystems" / "apps-entities-rls.md").read_text(encoding="utf-8")
    arch = (ROOT / "docs" / "architecture" / "agent-server-architecture.md").read_text(
        encoding="utf-8"
    )

    assert f"{orm_count} 张" in data_model
    assert f"{rls_count} 张" in data_model
    assert "0027_p0_perf_recovery_indexes" in data_model
    assert "缺失表结构规划" not in data_model

    assert f"{rls_count} 张" in app_iso
    assert "14 张业务表" not in app_iso
    assert "暂不支持跨 App 共享绑定" not in app_iso
    assert "无独立工具授权表" not in app_iso

    assert f"{orm_count} 张" in apps_rls
    assert f"{rls_count} 张" in apps_rls
    assert "0001`..`0030" in apps_rls

    assert "_StatelessRequestADKAgent" not in arch
    assert "待 P0-B" not in arch


def test_alembic_revision_ids_fit_default_varchar32() -> None:
    versions_dir = ROOT / "alembic" / "versions"
    files = sorted(versions_dir.glob("*.py"))
    assert files, "Expected Alembic migration files"
    too_long: list[tuple[str, str, int]] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        match = re.search(r'^revision\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
        assert match, f"Missing revision assignment in {path.name}"
        rev = match.group(1)
        if len(rev) > 32:
            too_long.append((path.name, rev, len(rev)))
    assert not too_long, f"Alembic revision IDs exceed VARCHAR(32): {too_long}"


def test_all_four_sdks_cover_core_end_user_routes_and_sync_rule_documented() -> None:
    """Guard against silent drift between backend end-user API routes and all 4 SDKs."""
    sdk_trees = {
        "python": (ROOT / "sdk" / "python" / "saas_agent_sdk", {".py"}),
        "typescript": (ROOT / "sdk" / "typescript" / "src", {".ts"}),
        "android": (
            ROOT / "sdk" / "android" / "saas-agent-core" / "src" / "main",
            {".kt"},
        ),
        "swift": (ROOT / "sdk" / "swift" / "Sources", {".swift"}),
    }

    required_route_markers = (
        "/v1/auth/refresh",
        "/v1/auth/logout",
        "/v1/auth/ws-ticket",
        "/v1/users/me",
        "/v1/users/me/token",
        "/v1/users/me/usage",
        "/v1/users/me/usage/records",
        "/v1/users/me/credits",
        "/v1/users/me/credits/ledger",
        "/v1/apps/me",
        "/v1/apps/me/agents",
        "/v1/models",
        "/agui/capabilities",
        "/v1/a2ui/catalogs",
        "/v1/conversations",
        "/rotate-session",
        "/rewind",
        "/adk-sessions",
        "/artifacts",
        "/v1/runs",
        "/events/history",
        "/steps",
        "/cancel",
        "/resume",
        "/v1/files",
        "/v1/media/models",
        "/v1/media/images/generate",
        "/v1/media/videos/generate",
        "/v1/media/tasks/",
        "/v1/memories",
        "/v1/memories/search",
        "/v1/memories/merge",
        "/v1/memories/profile",
        "/v1/memories/dream-review",
        "/v1/knowledge-bases",
        "/v1/knowledge-bases/search",
        "/documents",
        "/chunks",
        "/v1/routines",
        "/trigger",
        "/v1/sandboxes",
        "/audit-logs",
        "/renew",
        "/v1/user-credentials",
        "/v1/ws/conversations/",
    )

    for sdk_name, (root_dir, exts) in sdk_trees.items():
        combined = "\n".join(
            p.read_text(encoding="utf-8", errors="ignore")
            for p in root_dir.rglob("*")
            if p.is_file() and p.suffix in exts
        )
        missing = [marker for marker in required_route_markers if marker not in combined]
        assert not missing, f"{sdk_name} SDK is missing route markers: {missing}"

    # Verify agents.md §13 and docs/code-standards.md require syncing all 4 SDKs.
    agents_md = (ROOT / "agents.md").read_text(encoding="utf-8")
    standards_md = (ROOT / "docs" / "code-standards.md").read_text(encoding="utf-8")
    for doc_name, text in (("agents.md", agents_md), ("docs/code-standards.md", standards_md)):
        for sdk_ref in ("sdk/python/", "sdk/typescript/", "sdk/android/", "sdk/swift/"):
            assert sdk_ref in text, f"{doc_name} must require syncing {sdk_ref}"
    assert "服务端代码接口修改必须同步四端 SDK" in standards_md
