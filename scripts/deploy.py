#!/usr/bin/env python3
"""One-command incremental SSH deployment script for saasagent.

Stdlib-only helper designed to work cleanly from Windows PowerShell, macOS,
and Linux without touching remote `.env` or `.venv` unexpectedly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any

DEFAULT_HOST = os.environ.get("SAAS_AGENT_DEPLOY_HOST", "linux-server")
DEFAULT_REMOTE_DIR = os.environ.get("SAAS_AGENT_DEPLOY_REMOTE_DIR", "/www/wwwroot/agent.bahew.com")
DEFAULT_SERVICE = os.environ.get("SAAS_AGENT_DEPLOY_SERVICE", "saasagent.service")
DEFAULT_HEALTH_URL = os.environ.get("SAAS_AGENT_DEPLOY_HEALTH_URL", "http://127.0.0.1:8080")

SYNC_TARGETS: tuple[str, ...] = (
    "src",
    "admin/src",
    "admin/dist",
    "alembic",
    "scripts",
    "skills",
    "pyproject.toml",
    "uv.lock",
    "alembic.ini",
)

EXCLUDED_DIRS = {"__pycache__", "node_modules", ".pytest_cache"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo"}
EXCLUDED_NAMES = {".DS_Store"}
DEPS_FILES = {"pyproject.toml", "uv.lock"}
INDEX_HTML_REL = "admin/dist/index.html"

ENV_KEY_RE = re.compile(r"^([A-Z0-9_]+)=")


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except Exception:
                pass


def _should_skip_rel(rel_parts: tuple[str, ...]) -> bool:
    for part in rel_parts[:-1]:
        if part in EXCLUDED_DIRS or part.endswith(".egg-info"):
            return True
    name = rel_parts[-1]
    if name in EXCLUDED_NAMES or name in EXCLUDED_DIRS or name.endswith(".egg-info"):
        return True
    for suffix in EXCLUDED_SUFFIXES:
        if name.endswith(suffix):
            return True
    return False


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_local_manifest(repo_root: pathlib.Path) -> dict[str, str]:
    manifest: dict[str, str] = {}
    for target in SYNC_TARGETS:
        p = repo_root / target
        if not p.exists():
            continue
        if p.is_file():
            rel = p.relative_to(repo_root).as_posix()
            if not _should_skip_rel(p.relative_to(repo_root).parts):
                manifest[rel] = _sha256_file(p)
        else:
            for item in p.rglob("*"):
                if not item.is_file():
                    continue
                rel_path = item.relative_to(repo_root)
                if _should_skip_rel(rel_path.parts):
                    continue
                manifest[rel_path.as_posix()] = _sha256_file(item)
    return manifest


def collect_env_keys(env_path: pathlib.Path) -> list[str]:
    if not env_path.is_file():
        return []
    keys: set[str] = set()
    for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = ENV_KEY_RE.match(line.strip())
        if m:
            keys.add(m.group(1))
    return sorted(keys)


def _decode(data: bytes | None) -> str:
    if not data:
        return ""
    return data.decode("utf-8", errors="replace")


def run_cmd(
    cmd: list[str],
    *,
    cwd: pathlib.Path | None = None,
    input_text: str | None = None,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    input_bytes: bytes | None = None
    if input_text is not None:
        input_bytes = input_text.replace("\r\n", "\n").encode("utf-8")
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        input=input_bytes,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        check=False,
    )
    if check and proc.returncode != 0:
        out = _decode(proc.stdout).strip()
        err = _decode(proc.stderr).strip()
        details = "\n".join(part for part in (out, err) if part)
        raise RuntimeError(
            f"Command failed (exit {proc.returncode}): {' '.join(cmd)}"
            + (f"\n{details}" if details else "")
        )
    return proc


def ssh_python(
    host: str,
    remote_dir: str,
    script: str,
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    remote_py = f"{remote_dir.rstrip('/')}/.venv/bin/python3"
    return run_cmd(
        ["ssh", host, shlex.quote(remote_py), "-"],
        input_text=script,
        check=check,
    )


def ssh_bash(
    host: str,
    script: str,
    *,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    return run_cmd(
        ["ssh", host, "bash", "-s"],
        input_text=script,
        check=check,
        capture=capture,
    )


def fetch_remote_manifest_and_env_keys(
    host: str,
    remote_dir: str,
) -> tuple[dict[str, str], list[str]]:
    payload = {
        "remote_dir": remote_dir,
        "targets": list(SYNC_TARGETS),
        "excluded_dirs": sorted(EXCLUDED_DIRS),
        "excluded_suffixes": sorted(EXCLUDED_SUFFIXES),
        "excluded_names": sorted(EXCLUDED_NAMES),
    }
    script = f"""
import hashlib, json, pathlib, re

cfg = json.loads({json.dumps(json.dumps(payload))})
root = pathlib.Path(cfg["remote_dir"])
if not root.is_dir():
    raise SystemExit(f"Remote directory not found: {{root}}")

excluded_dirs = set(cfg["excluded_dirs"])
excluded_suffixes = tuple(cfg["excluded_suffixes"])
excluded_names = set(cfg["excluded_names"])

def should_skip(parts):
    for part in parts[:-1]:
        if part in excluded_dirs or part.endswith(".egg-info"):
            return True
    name = parts[-1]
    if name in excluded_names or name in excluded_dirs or name.endswith(".egg-info"):
        return True
    return name.endswith(excluded_suffixes)

def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

manifest = {{}}
for target in cfg["targets"]:
    p = root / target
    if not p.exists():
        continue
    if p.is_file():
        rel_parts = p.relative_to(root).parts
        if not should_skip(rel_parts):
            manifest[p.relative_to(root).as_posix()] = sha256_file(p)
    else:
        for item in p.rglob("*"):
            if not item.is_file():
                continue
            rel_path = item.relative_to(root)
            if should_skip(rel_path.parts):
                continue
            manifest[rel_path.as_posix()] = sha256_file(item)

env_keys = []
env_file = root / ".env"
if env_file.is_file():
    key_re = re.compile(r"^([A-Z0-9_]+)=")
    keys = set()
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = key_re.match(line.strip())
        if m:
            keys.add(m.group(1))
    env_keys = sorted(keys)

print(json.dumps({{"manifest": manifest, "env_keys": env_keys}}))
"""
    proc = ssh_python(host, remote_dir, script)
    data = json.loads(_decode(proc.stdout))
    return dict(data["manifest"]), list(data["env_keys"])


def compute_diff(
    local_manifest: dict[str, str],
    remote_manifest: dict[str, str],
) -> tuple[list[str], list[str], list[str]]:
    local_keys = set(local_manifest)
    remote_keys = set(remote_manifest)
    only_local = sorted(local_keys - remote_keys)
    only_remote = sorted(remote_keys - local_keys)
    changed = sorted(k for k in (local_keys & remote_keys) if local_manifest[k] != remote_manifest[k])
    return only_local, only_remote, changed


def build_admin_frontend(repo_root: pathlib.Path) -> None:
    admin_dir = repo_root / "admin"
    if not admin_dir.is_dir():
        raise RuntimeError(f"Admin directory not found: {admin_dir}")
    npm_exe = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm_exe:
        raise RuntimeError("npm executable not found on PATH (use --skip-admin-build to bypass).")
    print(f"[1/7] Building admin frontend via {npm_exe} run build ...")
    run_cmd([npm_exe, "run", "build"], cwd=admin_dir, capture=False)
    index_html = admin_dir / "dist" / "index.html"
    if not index_html.is_file():
        raise RuntimeError(f"Admin build finished but missing {index_html}")


def upload_and_cleanup(
    repo_root: pathlib.Path,
    host: str,
    remote_dir: str,
    to_upload: list[str],
    to_delete: list[str],
) -> None:
    remote_tar = ""
    if to_upload:
        # Place admin/dist/index.html last so assets are extracted before index.html points to them.
        ordered_upload = sorted(to_upload, key=lambda rel: (rel == INDEX_HTML_REL, rel))
        remote_tar = f"/tmp/saasagent_deploy_{os.getpid()}_{int(time.time())}.tar.gz"
        with tempfile.TemporaryDirectory() as tmpdir:
            local_tar = pathlib.Path(tmpdir) / "deploy.tar.gz"
            with tarfile.open(local_tar, "w:gz") as tf:
                for rel in ordered_upload:
                    tf.add(repo_root / rel, arcname=rel, recursive=False)
            size_kb = local_tar.stat().st_size / 1024.0
            print(f"      Uploading {len(ordered_upload)} file(s) ({size_kb:.1f} KiB) -> {remote_tar}")
            run_cmd(["scp", str(local_tar), f"{host}:{remote_tar}"])

    apply_cfg = {
        "remote_dir": remote_dir,
        "remote_tar": remote_tar,
        "to_delete": to_delete,
        "targets": list(SYNC_TARGETS),
    }
    remote_apply_script = f"""
import json, pathlib, shutil, tarfile

cfg = json.loads({json.dumps(json.dumps(apply_cfg))})
root = pathlib.Path(cfg["remote_dir"]).resolve()
remote_tar = cfg["remote_tar"]
targets = cfg["targets"]

def is_under_root(path_obj):
    try:
        path_obj.relative_to(root)
        return True
    except ValueError:
        return False

def is_allowed_target(rel_posix):
    for t in targets:
        if rel_posix == t or rel_posix.startswith(t + "/"):
            return True
    return False

try:
    if remote_tar:
        tar_path = pathlib.Path(remote_tar)
        with tarfile.open(tar_path, "r:gz") as tf:
            for member in tf.getmembers():
                if not member.isreg():
                    raise RuntimeError(f"Refusing non-regular archive member: {{member.name}}")
                rel = pathlib.PurePosixPath(member.name)
                if rel.is_absolute() or ".." in rel.parts:
                    raise RuntimeError(f"Refusing unsafe archive path: {{member.name}}")
                rel_posix = rel.as_posix()
                if not is_allowed_target(rel_posix):
                    raise RuntimeError(f"Refusing path outside SYNC_TARGETS: {{rel_posix}}")
                dest = (root / rel_posix).resolve()
                if not is_under_root(dest):
                    raise RuntimeError(f"Path traversal blocked: {{member.name}}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                src_fh = tf.extractfile(member)
                if src_fh is None:
                    raise RuntimeError(f"Unable to read archive member: {{member.name}}")
                with src_fh, dest.open("wb") as out_fh:
                    shutil.copyfileobj(src_fh, out_fh)
        print(f"EXTRACTED_OK")

    deleted = 0
    for rel_posix in cfg["to_delete"]:
        rel = pathlib.PurePosixPath(rel_posix)
        if rel.is_absolute() or ".." in rel.parts or not is_allowed_target(rel_posix):
            raise RuntimeError(f"Refusing unsafe delete path: {{rel_posix}}")
        target_path = (root / rel_posix).resolve()
        if not is_under_root(target_path):
            raise RuntimeError(f"Delete path traversal blocked: {{rel_posix}}")
        if target_path.is_file() or target_path.is_symlink():
            target_path.unlink()
            deleted += 1
    if deleted:
        print(f"DELETED_COUNT={{deleted}}")
finally:
    if remote_tar:
        try:
            pathlib.Path(remote_tar).unlink(missing_ok=True)
        except Exception:
            pass
"""
    proc = ssh_python(host, remote_dir, remote_apply_script)
    out = _decode(proc.stdout).strip()
    if out:
        for line in out.splitlines():
            print(f"      {line}")


def verify_remote_http(
    host: str,
    remote_dir: str,
    health_url: str,
) -> dict[str, Any]:
    cfg = {"health_url": health_url.rstrip("/")}
    script = f"""
import json, re, time, urllib.error, urllib.request

base = json.loads({json.dumps(json.dumps(cfg))})["health_url"]

def http_get(url):
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()

deadline = time.time() + 15.0
last_err = None
health_data = None
while time.time() < deadline:
    try:
        code, _ct, body = http_get(base + "/healthz")
        data = json.loads(body.decode("utf-8"))
        if code == 200 and data.get("status") == "ok":
            health_data = data
            break
        last_err = f"HTTP {{code}}: {{data}}"
    except Exception as exc:
        last_err = str(exc)
    time.sleep(1.0)
if health_data is None:
    raise SystemExit(f"/healthz failed after 15s: {{last_err}}")

code, _ct, body = http_get(base + "/readyz")
ready_data = json.loads(body.decode("utf-8"))
if code != 200 or ready_data.get("status") != "ready" or ready_data.get("postgresql") is not True or ready_data.get("redis") is not True:
    raise SystemExit(f"/readyz check failed (HTTP {{code}}): {{ready_data}}")

code, _ct, body = http_get(base + "/admin/")
if code != 200:
    raise SystemExit(f"/admin/ returned HTTP {{code}}")
html = body.decode("utf-8", errors="replace")
m = re.search(r"index-[A-Za-z0-9_-]+\\.js", html)
if not m:
    raise SystemExit("Could not find index-*.js bundle reference in /admin/ HTML")
bundle_name = m.group(0)

# Must use GET because FastAPI SPA route returns 405 for HEAD.
asset_code, asset_ct, asset_body = http_get(f"{{base}}/admin/assets/{{bundle_name}}")
if asset_code != 200:
    raise SystemExit(f"/admin/assets/{{bundle_name}} returned HTTP {{asset_code}}")

print(json.dumps({{
    "healthz": health_data,
    "readyz": ready_data,
    "bundle": bundle_name,
    "bundle_content_type": asset_ct,
    "bundle_bytes": len(asset_body),
}}))
"""
    proc = ssh_python(host, remote_dir, script)
    return dict(json.loads(_decode(proc.stdout)))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Incremental SSH deployer for saasagent (does not overwrite remote .env)."
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="SSH host alias (required, or set SAAS_AGENT_DEPLOY_HOST)",
    )
    parser.add_argument(
        "--remote-dir",
        default=DEFAULT_REMOTE_DIR,
        help="Remote deployment directory (required, or set SAAS_AGENT_DEPLOY_REMOTE_DIR)",
    )
    parser.add_argument(
        "--service",
        default=DEFAULT_SERVICE,
        help=f"systemd unit name (default: {DEFAULT_SERVICE})",
    )
    parser.add_argument(
        "--health-url",
        default=DEFAULT_HEALTH_URL,
        help=f"Base URL on remote host for health checks (default: {DEFAULT_HEALTH_URL})",
    )
    parser.add_argument(
        "--skip-admin-build",
        action="store_true",
        help="Skip running `npm run build` in admin/.",
    )
    parser.add_argument(
        "--skip-migrate",
        action="store_true",
        help="Skip running `alembic upgrade head` on remote.",
    )
    parser.add_argument(
        "--sync-deps",
        action="store_true",
        help="Force `uv sync --frozen --no-dev` on remote even if pyproject.toml/uv.lock are unchanged.",
    )
    parser.add_argument(
        "--skip-deps",
        action="store_true",
        help="Skip `uv sync --frozen --no-dev` even if pyproject.toml/uv.lock changed.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect file diff and .env key warnings without rebuilding or modifying remote.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = parse_args(argv)
    if not args.host or not args.remote_dir:
        raise SystemExit(
            "Please specify --host and --remote-dir "
            "(or set SAAS_AGENT_DEPLOY_HOST and SAAS_AGENT_DEPLOY_REMOTE_DIR)."
        )
    if args.sync_deps and args.skip_deps:
        raise SystemExit("Cannot pass both --sync-deps and --skip-deps.")

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    remote_dir = args.remote_dir.rstrip("/")

    # Step 1: Build admin frontend
    if args.dry_run:
        print("[1/7] Skipping admin build (--dry-run).")
    elif args.skip_admin_build:
        print("[1/7] Skipping admin build (--skip-admin-build).")
    else:
        build_admin_frontend(repo_root)

    # Step 2: Diff local vs remote manifests and audit .env keys
    print(f"[2/7] Comparing local manifest with {args.host}:{remote_dir} ...")
    local_manifest = collect_local_manifest(repo_root)
    remote_manifest, remote_env_keys = fetch_remote_manifest_and_env_keys(args.host, remote_dir)
    only_local, only_remote, changed = compute_diff(local_manifest, remote_manifest)
    to_upload = sorted(set(only_local) | set(changed))
    to_delete = list(only_remote)
    deps_changed = any(f in DEPS_FILES for f in to_upload)

    print(
        f"      Diff: only_local={len(only_local)}, changed={len(changed)}, "
        f"only_remote={len(only_remote)}, deps_changed={deps_changed}"
    )
    for rel in only_local:
        print(f"      [+NEW] {rel}")
    for rel in changed:
        print(f"      [~MOD] {rel}")
    for rel in only_remote:
        print(f"      [-DEL] {rel}")

    example_env_keys = collect_env_keys(repo_root / ".env.example")
    if example_env_keys:
        missing_env = sorted(set(example_env_keys) - set(remote_env_keys))
        if missing_env:
            print(
                f"      [WARN] {len(missing_env)} key(s) in .env.example are missing in remote .env:"
            )
            for key in missing_env:
                print(f"             - {key}")
        else:
            print(
                f"      [OK] All {len(example_env_keys)} key(s) from .env.example exist in remote .env."
            )

    if args.dry_run:
        print("Dry-run complete. No remote files or services were modified.")
        return 0

    # Step 3: Upload changed/new files & remove stale remote files
    if to_upload or to_delete:
        print(f"[3/7] Syncing {len(to_upload)} upload(s) and {len(to_delete)} deletion(s) ...")
        upload_and_cleanup(repo_root, args.host, remote_dir, to_upload, to_delete)
    else:
        print("[3/7] Files already in sync; nothing to upload or delete.")

    # Step 4: Conditional uv dependency sync
    if (args.sync_deps or deps_changed) and not args.skip_deps:
        reason = "--sync-deps" if args.sync_deps else "pyproject.toml/uv.lock changed"
        print(f"[4/7] Running `uv sync --frozen --no-dev` ({reason}) ...")
        proc = ssh_bash(args.host, f"cd {shlex.quote(remote_dir)} && uv sync --frozen --no-dev")
        out = _decode(proc.stdout).strip()
        if out:
            print(out)
    else:
        print("[4/7] Skipping dependency sync.")

    # Step 5: Pre-restart import check & Alembic migration
    print("[5/7] Checking remote imports and database migrations ...")
    import_proc = ssh_python(
        args.host,
        remote_dir,
        "import saas_agent.main\nprint('IMPORT_OK')\n",
    )
    print(f"      {_decode(import_proc.stdout).strip()}")

    if args.skip_migrate:
        print("      Skipping alembic migration (--skip-migrate).")
    else:
        mig_proc = ssh_bash(
            args.host,
            f"cd {shlex.quote(remote_dir)} && .venv/bin/alembic upgrade head && .venv/bin/alembic current",
        )
        for line in _decode(mig_proc.stdout).strip().splitlines():
            print(f"      {line}")

    # Step 6: Restart systemd service
    print(f"[6/7] Restarting {args.service} ...")
    svc_q = shlex.quote(args.service)
    status_proc = ssh_bash(
        args.host,
        f"systemctl restart {svc_q} && systemctl is-active {svc_q}",
    )
    svc_state = _decode(status_proc.stdout).strip()
    if svc_state != "active":
        raise RuntimeError(f"Service {args.service} is not active after restart: {svc_state!r}")
    print(f"      Service state: {svc_state}")

    # Step 7: Post-deploy HTTP, journal, and SHA-256 verification
    print("[7/7] Verifying health endpoints, admin bundle, logs, and SHA-256 sync ...")
    verify_result = verify_remote_http(args.host, remote_dir, args.health_url)
    print(f"      /healthz -> {verify_result['healthz']}")
    print(f"      /readyz  -> {verify_result['readyz']}")
    print(
        f"      /admin/assets/{verify_result['bundle']} -> 200 "
        f"({verify_result['bundle_content_type']}, {verify_result['bundle_bytes']} bytes)"
    )

    log_proc = ssh_bash(
        args.host,
        f"journalctl -u {svc_q} -n 15 --no-pager",
        check=False,
    )
    print("      --- Recent journalctl ---")
    for line in _decode(log_proc.stdout).strip().splitlines():
        print(f"      {line}")

    post_local = collect_local_manifest(repo_root)
    post_remote, _ = fetch_remote_manifest_and_env_keys(args.host, remote_dir)
    p_only_local, p_only_remote, p_changed = compute_diff(post_local, post_remote)
    print(
        f"      Post-sync SHA-256: ONLY_LOCAL={len(p_only_local)}, "
        f"ONLY_REMOTE={len(p_only_remote)}, CHANGED={len(p_changed)}"
    )
    if p_only_local or p_only_remote or p_changed:
        raise RuntimeError(
            f"Post-deploy hash mismatch: only_local={p_only_local}, "
            f"only_remote={p_only_remote}, changed={p_changed}"
        )

    print("Deployment completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
