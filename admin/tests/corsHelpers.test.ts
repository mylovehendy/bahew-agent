import assert from "node:assert/strict";
import test from "node:test";

import {
  extractAppCorsConfig,
  formatAppCorsSummary,
  mergeAppCorsSettings,
  normalizeCorsOrigin,
  parseCorsOriginsInput,
} from "../src/lib/corsHelpers.ts";

test("normalizeCorsOrigin canonicalizes valid origins and rejects invalid inputs", () => {
  assert.deepEqual(normalizeCorsOrigin("https://App.Example.com/"), {
    origin: "https://app.example.com",
  });
  assert.deepEqual(normalizeCorsOrigin("https://app.example.com:443"), {
    origin: "https://app.example.com",
  });
  assert.deepEqual(normalizeCorsOrigin("http://localhost:80/"), {
    origin: "http://localhost",
  });
  assert.deepEqual(normalizeCorsOrigin("http://localhost:5173"), {
    origin: "http://localhost:5173",
  });
  assert.deepEqual(normalizeCorsOrigin("http://[::1]:4173/"), {
    origin: "http://[::1]:4173",
  });

  for (const bad of [
    "",
    "*",
    "https://*.example.com",
    "ftp://example.com",
    "example.com",
    "https://example.com/api",
    "https://example.com?a=1",
    "https://example.com#frag",
    "https://user:pass@example.com",
    "https://example.com:99999",
  ]) {
    const res = normalizeCorsOrigin(bad);
    assert.ok(res.error, `expected error for ${bad}`);
  }
});

test("parseCorsOriginsInput splits, deduplicates, and reports errors", () => {
  const ok = parseCorsOriginsInput(
    "https://a.example.com/, http://localhost:5173\nhttps://A.example.com:443;http://127.0.0.1:3000",
  );
  assert.deepEqual(ok.errors, []);
  assert.deepEqual(ok.origins, [
    "https://a.example.com",
    "http://localhost:5173",
    "http://127.0.0.1:3000",
  ]);

  const mixed = parseCorsOriginsInput("https://ok.example.com, https://bad.example.com/path, *");
  assert.deepEqual(mixed.origins, ["https://ok.example.com"]);
  assert.equal(mixed.errors.length, 2);
});

test("extractAppCorsConfig, mergeAppCorsSettings, and formatAppCorsSummary preserve reserved keys", () => {
  const existing = {
    credit_deduction_scope: "user",
    storage_quota_bytes: 102400,
    monthly_token_limit: 500000,
    cors_allow_origins: ["https://old.example.com/"],
    cors_allow_localhost: true,
  };

  assert.deepEqual(extractAppCorsConfig(existing), {
    origins: ["https://old.example.com"],
    allowLocalhost: true,
  });
  assert.equal(formatAppCorsSummary(existing), "本地 + 1 个域名");
  assert.equal(formatAppCorsSummary({ cors_allow_localhost: true }), "仅本地开发");
  assert.equal(formatAppCorsSummary({ cors_allow_origins: ["https://a.com"] }), "1 个域名");
  assert.equal(formatAppCorsSummary({}), "未配置");

  const merged = mergeAppCorsSettings(
    existing,
    {
      origins: ["https://new.example.com/", "https://new.example.com"],
      allowLocalhost: false,
    },
    { isSuperadmin: false },
  );
  assert.equal(merged.credit_deduction_scope, "user");
  assert.equal(merged.storage_quota_bytes, 102400);
  assert.equal(merged.monthly_token_limit, 500000);
  assert.deepEqual(merged.cors_allow_origins, ["https://new.example.com"]);
  assert.equal(merged.cors_allow_localhost, false);
});

test("normalizeCorsOrigin and parseCorsOriginsInput support allowWildcard only for standalone '*'", () => {
  assert.deepEqual(normalizeCorsOrigin("*", { allowWildcard: true }), { origin: "*" });
  assert.ok(normalizeCorsOrigin("https://*.example.com", { allowWildcard: true }).error);
  const parsed = parseCorsOriginsInput("*, https://app.example.com/, https://*.bad.com", {
    allowWildcard: true,
  });
  assert.deepEqual(parsed.origins, ["*", "https://app.example.com"]);
  assert.equal(parsed.errors.length, 1);
});
