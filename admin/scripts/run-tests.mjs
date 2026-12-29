import { build } from "esbuild";
import { mkdtempSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { spawnSync } from "node:child_process";

const testsDir = resolve("tests");
const testFiles = readdirSync(testsDir)
  .filter((name) => name.endsWith(".test.ts"))
  .map((name) => join(testsDir, name));

if (testFiles.length === 0) {
  console.error("No test files found in admin/tests");
  process.exit(1);
}

const outDir = mkdtempSync(join(tmpdir(), "saas-agent-admin-tests-"));

try {
  await build({
    entryPoints: testFiles,
    outdir: outDir,
    bundle: true,
    platform: "node",
    format: "esm",
    target: "node20",
    outExtension: { ".js": ".mjs" },
    packages: "external",
    define: {
      "import.meta.env": "{}",
    },
  });

  const builtFiles = readdirSync(outDir)
    .filter((name) => name.endsWith(".mjs"))
    .map((name) => join(outDir, name));

  const res = spawnSync(process.execPath, ["--test", ...builtFiles], {
    stdio: "inherit",
  });
  process.exit(res.status ?? 1);
} finally {
  rmSync(outDir, { recursive: true, force: true });
}
