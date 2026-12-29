"""Regression tests for Refine Admin Dashboard SPA mount (`/admin`), public landing page (`/`), and `/console` removal."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from saas_agent.api_gateway.routers.admin_ui import resolve_admin_dist_dir
from saas_agent.config import Settings
from saas_agent.main import create_app


def test_admin_spa_mount_landing_page_and_console_removed(test_settings: Settings) -> None:
    dist_dir = resolve_admin_dist_dir()
    index_file = dist_dir / "index.html"
    assert index_file.is_file(), f"Expected built admin UI at {index_file}"

    app = create_app(test_settings)
    with TestClient(app) as client:
        # 1. /admin redirects to /admin/
        redir = client.get("/admin", follow_redirects=False)
        assert redir.status_code == 307
        assert redir.headers["location"] == "/admin/"

        # 2. /admin/ serves built Refine SPA HTML
        root = client.get("/admin/")
        assert root.status_code == 200
        assert '<div id="root"></div>' in root.text

        # 3. Client-side SPA route falls back to index.html
        spa_route = client.get("/admin/agents")
        assert spa_route.status_code == 200
        assert '<div id="root"></div>' in spa_route.text

        # 4. Built asset file under /admin/assets/* is served with JS content-type
        assets_dir = Path(dist_dir) / "assets"
        js_files = list(assets_dir.glob("*.js"))
        assert js_files, "Expected at least one JS bundle in admin/dist/assets"
        asset_resp = client.get(f"/admin/assets/{js_files[0].name}")
        assert asset_resp.status_code == 200

        # 5. Path traversal outside dist_dir is blocked
        traversal = client.get("/admin/%2e%2e/package.json")
        assert traversal.status_code in (200, 404)
        assert '"@refinedev/core"' not in traversal.text

        # 6. Root `/` and `/index.html` serve the Bahew Agent SaaS landing page instead of placeholder / Web Console
        for path in ("/", "/index.html"):
            landing = client.get(path)
            assert landing.status_code == 200
            assert "Welcome to the World of AI." not in landing.text
            assert "Bahew Agent" in landing.text
            assert "https://docs.bahew.com" in landing.text
            assert "https://docs.bahew.com/llms.txt" in landing.text
            assert "复制给 AI 接入" in landing.text
            assert "copyAiPromptBtn" in landing.text
            assert 'data-i18n-prompt="hero.promptCopy"' in landing.text
            assert "DeepSeek" in landing.text
            assert "BYOK" in landing.text
            assert "copyComposeBtn" not in landing.text
            assert "/admin/" in landing.text
            assert "Google ADK" in landing.text
            assert "AG-UI" in landing.text
            assert "PostgreSQL" in landing.text
            assert "FORCE ROW LEVEL SECURITY" in landing.text
            assert "/landing-assets/styles.css" in landing.text
            assert "/landing-assets/i18n.js" in landing.text
            assert "/landing-assets/app.js" in landing.text
            assert "data-lang-choice" in landing.text
            assert "data-lang-toggle" in landing.text
            assert "AI Agent Server 控制台" not in landing.text
            assert "runSandboxQuickstart" not in landing.text
            assert 'id="pricing"' not in landing.text
            assert 'href="#pricing"' not in landing.text
            assert "pricing-grid" not in landing.text

        # 6b. Landing static assets are served with expected content-types and traversal is blocked
        css_resp = client.get("/landing-assets/styles.css")
        assert css_resp.status_code == 200
        assert "text/css" in css_resp.headers.get("content-type", "")
        assert ".ai-prompt-pill" in css_resp.text

        i18n_resp = client.get("/landing-assets/i18n.js")
        assert i18n_resp.status_code == 200
        assert "javascript" in i18n_resp.headers.get("content-type", "")
        assert "BahewI18n" in i18n_resp.text
        assert "hero.promptCopy" in i18n_resp.text
        assert "guide.yes4Title" in i18n_resp.text
        assert "/v1/apps/users/exchange-token" in i18n_resp.text
        assert "AguiEventReducer" in i18n_resp.text

        js_resp = client.get("/landing-assets/app.js")
        assert js_resp.status_code == 200
        assert "javascript" in js_resp.headers.get("content-type", "")
        assert "copyAiPromptBtn" in js_resp.text

        webp_resp = client.get("/landing-assets/assets/admin-dashboard.webp")
        assert webp_resp.status_code == 200
        assert "image/webp" in webp_resp.headers.get("content-type", "")

        for bad_path in (
            "/landing-assets/%2e%2e/main.py",
            "/landing-assets/..%2f..%2fconfig.py",
        ):
            bad_resp = client.get(bad_path)
            assert bad_resp.status_code == 404

        # 7. /console playground route is completely removed
        console = client.get("/console")
        assert console.status_code == 404


def test_landing_page_i18n_completeness_and_browser_detection() -> None:
    landing_dir = Path(__file__).resolve().parents[2] / "src" / "saas_agent" / "static" / "landing"
    html_text = (landing_dir / "index.html").read_text(encoding="utf-8")
    i18n_path = landing_dir / "i18n.js"
    assert i18n_path.is_file(), f"Expected i18n module at {i18n_path}"

    referenced_keys = sorted(
        set(
            re.findall(
                r'data-i18n(?:-(?:html|aria|alt|title|href|prompt|caption|fact|tour-title|tour-desc))?="([^"]+)"',
                html_text,
            )
        )
    )
    assert referenced_keys, "Expected data-i18n* attributes in landing index.html"

    node_script = """
const assert = require("node:assert/strict");
const path = process.argv[1];
const referencedKeys = JSON.parse(process.argv[2]);
const i18n = require(path);

const zhKeys = Object.keys(i18n.TRANSLATIONS.zh).sort();
const enKeys = Object.keys(i18n.TRANSLATIONS.en).sort();
assert.deepEqual(enKeys, zhKeys, "zh and en translation keys must match exactly");

for (const key of referencedKeys) {
  assert.ok(key in i18n.TRANSLATIONS.zh, `Missing zh key: ${key}`);
  assert.ok(key in i18n.TRANSLATIONS.en, `Missing en key: ${key}`);
  assert.ok(String(i18n.TRANSLATIONS.zh[key]).length > 0, `Empty zh value: ${key}`);
  assert.ok(String(i18n.TRANSLATIONS.en[key]).length > 0, `Empty en value: ${key}`);
}

const cjkRe = /[\\u4e00-\\u9fff]/;
for (const [k, v] of Object.entries(i18n.TRANSLATIONS.en)) {
  const values = Array.isArray(v) ? v : [v];
  for (const item of values) {
    assert.ok(!cjkRe.test(String(item)), `Unexpected CJK character in en key ${k}: ${item}`);
  }
}

assert.equal(i18n.TRANSLATIONS.zh["docs.url"], "https://docs.bahew.com/zh");
assert.equal(i18n.TRANSLATIONS.en["docs.url"], "https://docs.bahew.com");

const makeStorage = (val) => ({ getItem: () => val });
assert.equal(
  i18n.resolveLanguage({ search: "?lang=en", storage: makeStorage("zh"), nav: { languages: ["zh-CN"] } }),
  "en"
);
assert.equal(
  i18n.resolveLanguage({ search: "?lang=zh-CN", storage: makeStorage("en"), nav: { languages: ["en-US"] } }),
  "zh"
);
assert.equal(
  i18n.resolveLanguage({ search: "", storage: makeStorage("en"), nav: { languages: ["zh-CN"] } }),
  "en"
);
assert.equal(
  i18n.resolveLanguage({ search: "", storage: makeStorage(null), nav: { languages: ["zh-CN", "en-US"] } }),
  "zh"
);
assert.equal(
  i18n.resolveLanguage({ search: "", storage: makeStorage(null), nav: { languages: ["en-US", "zh-CN"] } }),
  "en"
);
assert.equal(
  i18n.resolveLanguage({ search: "", storage: makeStorage(null), nav: { languages: ["zh-TW"] } }),
  "zh"
);
assert.equal(
  i18n.resolveLanguage({ search: "", storage: makeStorage(null), nav: { languages: ["fr-FR", "de-DE"] } }),
  "en"
);
assert.equal(
  i18n.resolveLanguage({ search: "", storage: makeStorage(null), nav: { languages: ["ja-JP", "zh-HK"] } }),
  "zh"
);
assert.equal(
  i18n.resolveLanguage({ search: "", storage: makeStorage(null), nav: { languages: [], language: "en-GB" } }),
  "en"
);
assert.equal(
  i18n.resolveLanguage({ search: "", storage: makeStorage(null), nav: { languages: [] } }),
  "zh"
);
console.log("I18N_OK", referencedKeys.length);
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(i18n_path), json.dumps(referenced_keys)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node i18n check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "I18N_OK" in proc.stdout
