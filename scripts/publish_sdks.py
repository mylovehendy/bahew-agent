#!/usr/bin/env python3
"""Build, package, upload, and verify all four self-hosted client SDKs over SSH.

Publishes versioned artifacts alongside stable, versionless `latest` entry points
under `<remote_sdk_dir>/{typescript,python,android,swift}/` so clients and docs
do not depend on public registries or version-bump edits on routine updates.
"""

from __future__ import annotations

import argparse
import datetime as dt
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
import tomllib
import urllib.request
import zipfile
from typing import Any

DEFAULT_HOST = os.environ.get("SAAS_AGENT_DEPLOY_HOST", "linux-server")
DEFAULT_REMOTE_SDK_DIR = os.environ.get(
    "SAAS_AGENT_SDK_REMOTE_DIR", "/www/wwwroot/agent.bahew.com/downloads/sdk"
)
DEFAULT_BASE_URL = os.environ.get(
    "SAAS_AGENT_SDK_BASE_URL", "https://agent.bahew.com/downloads/sdk"
)

ALL_SDKS: tuple[str, ...] = ("typescript", "python", "android", "swift")
ANDROID_GROUP_ID = "com.saasagent.sdk"
ANDROID_GROUP_PATH = ANDROID_GROUP_ID.replace(".", "/")
ANDROID_ARTIFACTS: tuple[str, ...] = ("saas-agent-android", "saas-agent-core")
PYTHON_PACKAGE_NAME = "saas-agent-sdk"
PYTHON_DIST_PREFIX = "saas_agent_sdk"
SWIFT_EXCLUDED_DIRS = {".build", ".swiftpm", ".git", "__pycache__"}
SWIFT_EXCLUDED_NAMES = {".DS_Store"}


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except Exception:
                pass


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _resolve_npm() -> str:
    exe = shutil.which("npm.cmd") or shutil.which("npm")
    if not exe:
        raise RuntimeError("npm executable not found on PATH.")
    return exe


def _resolve_uv() -> str:
    exe = shutil.which("uv.exe") or shutil.which("uv")
    if not exe:
        raise RuntimeError("uv executable not found on PATH.")
    return exe


def _resolve_python(repo_root: pathlib.Path) -> str:
    win_venv = repo_root / ".venv" / "Scripts" / "python.exe"
    if win_venv.is_file():
        return str(win_venv)
    posix_venv = repo_root / ".venv" / "bin" / "python"
    if posix_venv.is_file():
        return str(posix_venv)
    return sys.executable


def _resolve_gradlew(android_dir: pathlib.Path) -> str:
    if os.name == "nt":
        candidate = android_dir / "gradlew.bat"
    else:
        candidate = android_dir / "gradlew"
    if not candidate.is_file():
        raise RuntimeError(f"Gradle wrapper not found: {candidate}")
    return str(candidate)


def _read_ts_version(ts_dir: pathlib.Path) -> str:
    pkg = json.loads((ts_dir / "package.json").read_text(encoding="utf-8"))
    version = str(pkg.get("version", "")).strip()
    if not version:
        raise RuntimeError(f"Missing version in {ts_dir / 'package.json'}")
    return version


def _read_python_version(py_dir: pathlib.Path) -> str:
    data = tomllib.loads((py_dir / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(data.get("project", {}).get("version", "")).strip()
    if not version:
        raise RuntimeError(f"Missing project.version in {py_dir / 'pyproject.toml'}")
    return version


def _read_android_version(android_dir: pathlib.Path) -> str:
    text = (android_dir / "build.gradle.kts").read_text(encoding="utf-8")
    m = re.search(
        r'val\s+publishVersion\s*=.*?\?:\s*"([^"]+)"',
        text,
        flags=re.DOTALL,
    )
    if not m:
        raise RuntimeError(f"Could not detect publishVersion default in {android_dir / 'build.gradle.kts'}")
    return m.group(1).strip()


def _read_swift_version(swift_dir: pathlib.Path, override: str | None) -> str:
    if override and override.strip():
        return override.strip()
    version_file = swift_dir / "VERSION"
    if version_file.is_file():
        val = version_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    return "0.1.0"


def _write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _stage_typescript(
    repo_root: pathlib.Path,
    staging_root: pathlib.Path,
    base_url: str,
    *,
    skip_tests: bool,
) -> dict[str, Any]:
    ts_dir = repo_root / "sdk" / "typescript"
    out_dir = staging_root / "typescript"
    out_dir.mkdir(parents=True, exist_ok=True)
    version = _read_ts_version(ts_dir)
    npm_exe = _resolve_npm()

    print(f"[typescript] Building @saas-agent/sdk {version} ...")
    run_cmd([npm_exe, "run", "typecheck"], cwd=ts_dir, capture=False)
    if not skip_tests:
        run_cmd([npm_exe, "run", "test"], cwd=ts_dir, capture=False)
    else:
        print("[typescript] Skipping tests (--skip-tests).")
    run_cmd([npm_exe, "run", "build"], cwd=ts_dir, capture=False)
    run_cmd([npm_exe, "pack", "--pack-destination", str(out_dir)], cwd=ts_dir, capture=False)

    versioned_tgz = out_dir / f"saas-agent-sdk-{version}.tgz"
    if not versioned_tgz.is_file():
        tgz_candidates = sorted(out_dir.glob("*.tgz"))
        raise RuntimeError(
            f"Expected {versioned_tgz.name} after npm pack, found: {[p.name for p in tgz_candidates]}"
        )
    latest_tgz = out_dir / "saas-agent-sdk-latest.tgz"
    shutil.copy2(versioned_tgz, latest_tgz)

    digest = _sha256_file(latest_tgz)
    meta: dict[str, Any] = {
        "name": "@saas-agent/sdk",
        "version": version,
        "license": "Apache-2.0",
        "latest_url": f"{base_url}/typescript/{latest_tgz.name}",
        "versioned_url": f"{base_url}/typescript/{versioned_tgz.name}",
        "sha256": digest,
        "updated_at": _utc_now_iso(),
    }
    _write_json(out_dir / "latest.json", meta)
    print(f"[typescript] Staged {versioned_tgz.name} and {latest_tgz.name} (sha256={digest[:12]}...)")
    return meta


def _stage_python(
    repo_root: pathlib.Path,
    staging_root: pathlib.Path,
    base_url: str,
    *,
    skip_tests: bool,
) -> dict[str, Any]:
    py_dir = repo_root / "sdk" / "python"
    out_dir = staging_root / "python"
    out_dir.mkdir(parents=True, exist_ok=True)
    version = _read_python_version(py_dir)
    py_exe = _resolve_python(repo_root)
    uv_exe = _resolve_uv()

    print(f"[python] Building {PYTHON_PACKAGE_NAME} {version} ...")
    if not skip_tests:
        run_cmd([py_exe, "-m", "pytest", "sdk/python/tests", "-v"], cwd=repo_root, capture=False)
    else:
        print("[python] Skipping tests (--skip-tests).")

    run_cmd([uv_exe, "build", "--out-dir", str(out_dir), str(py_dir)], cwd=repo_root, capture=False)

    whl_path = out_dir / f"{PYTHON_DIST_PREFIX}-{version}-py3-none-any.whl"
    sdist_path = out_dir / f"{PYTHON_DIST_PREFIX}-{version}.tar.gz"
    if not whl_path.is_file() or not sdist_path.is_file():
        found = sorted(p.name for p in out_dir.iterdir())
        raise RuntimeError(
            f"Expected wheel and sdist for {version}, found: {found}"
        )

    latest_sdist = out_dir / "saas-agent-python-sdk-latest.tar.gz"
    shutil.copy2(sdist_path, latest_sdist)

    wheel_sha = _sha256_file(whl_path)
    sdist_sha = _sha256_file(sdist_path)
    meta: dict[str, Any] = {
        "name": PYTHON_PACKAGE_NAME,
        "version": version,
        "license": "Apache-2.0",
        "simple_index_url": f"{base_url}/python/simple/",
        "latest_sdist_url": f"{base_url}/python/{latest_sdist.name}",
        "wheel_url": f"{base_url}/python/{whl_path.name}",
        "sdist_url": f"{base_url}/python/{sdist_path.name}",
        "wheel_sha256": wheel_sha,
        "sdist_sha256": sdist_sha,
        "updated_at": _utc_now_iso(),
    }
    _write_json(out_dir / "latest.json", meta)
    print(f"[python] Staged {whl_path.name}, {sdist_path.name}, and {latest_sdist.name}")
    return meta


def _write_android_zip(
    zip_path: pathlib.Path,
    top_dir: str,
    android_dir: pathlib.Path,
    staged_maven_dir: pathlib.Path,
    version: str,
) -> None:
    core_ver_dir = staged_maven_dir / ANDROID_GROUP_PATH / "saas-agent-core" / version
    lib_ver_dir = staged_maven_dir / ANDROID_GROUP_PATH / "saas-agent-android" / version

    libs_entries: list[tuple[pathlib.Path, str]] = [
        (lib_ver_dir / f"saas-agent-android-{version}.aar", f"saas-agent-android-{version}.aar"),
        (lib_ver_dir / f"saas-agent-android-{version}.aar", "saas-agent-android-latest.aar"),
        (
            lib_ver_dir / f"saas-agent-android-{version}-sources.jar",
            f"saas-agent-android-{version}-sources.jar",
        ),
        (core_ver_dir / f"saas-agent-core-{version}.jar", f"saas-agent-core-{version}.jar"),
        (core_ver_dir / f"saas-agent-core-{version}.jar", "saas-agent-core-latest.jar"),
        (
            core_ver_dir / f"saas-agent-core-{version}-sources.jar",
            f"saas-agent-core-{version}-sources.jar",
        ),
    ]

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for doc_name in ("README.md", "INTEGRATION.md", "LICENSE"):
            doc_path = android_dir / doc_name
            if doc_path.is_file():
                zf.write(doc_path, arcname=f"{top_dir}/{doc_name}")

        for src, dst_name in libs_entries:
            if not src.is_file():
                raise RuntimeError(f"Missing expected Android artifact: {src}")
            zf.write(src, arcname=f"{top_dir}/libs/{dst_name}")

        group_dir = staged_maven_dir / ANDROID_GROUP_PATH
        for item in sorted(group_dir.rglob("*")):
            if item.is_file():
                rel = item.relative_to(staged_maven_dir).as_posix()
                zf.write(item, arcname=f"{top_dir}/maven-repo/{rel}")


def _stage_android(
    repo_root: pathlib.Path,
    staging_root: pathlib.Path,
    base_url: str,
    *,
    skip_tests: bool,
) -> dict[str, Any]:
    android_dir = repo_root / "sdk" / "android"
    out_dir = staging_root / "android"
    maven_dir = out_dir / "maven"
    maven_dir.mkdir(parents=True, exist_ok=True)
    version = _read_android_version(android_dir)
    gradlew = _resolve_gradlew(android_dir)

    print(f"[android] Building {ANDROID_GROUP_ID} SDK {version} ...")
    if not skip_tests:
        run_cmd(
            [gradlew, ":saas-agent-core:test", ":saas-agent-android:testDebugUnitTest", "--no-daemon"],
            cwd=android_dir,
            capture=False,
        )
    else:
        print("[android] Skipping tests (--skip-tests).")

    maven_repo_arg = f"-Dmaven.repo.local={maven_dir.resolve().as_posix()}"
    run_cmd(
        [gradlew, "publishToMavenLocal", maven_repo_arg, "--no-daemon"],
        cwd=android_dir,
        capture=False,
    )

    for artifact_id in ANDROID_ARTIFACTS:
        artifact_root = maven_dir / ANDROID_GROUP_PATH / artifact_id
        local_meta = artifact_root / "maven-metadata-local.xml"
        if not local_meta.is_file():
            raise RuntimeError(f"Expected Gradle metadata file not found: {local_meta}")
        shutil.copy2(local_meta, artifact_root / "maven-metadata.xml")

    aar_src = maven_dir / ANDROID_GROUP_PATH / "saas-agent-android" / version / f"saas-agent-android-{version}.aar"
    core_jar_src = maven_dir / ANDROID_GROUP_PATH / "saas-agent-core" / version / f"saas-agent-core-{version}.jar"
    if not aar_src.is_file() or not core_jar_src.is_file():
        raise RuntimeError(f"Missing published AAR/JAR under {maven_dir}")

    versioned_aar = out_dir / f"saas-agent-android-{version}.aar"
    latest_aar = out_dir / "saas-agent-android-latest.aar"
    versioned_jar = out_dir / f"saas-agent-core-{version}.jar"
    latest_jar = out_dir / "saas-agent-core-latest.jar"
    shutil.copy2(aar_src, versioned_aar)
    shutil.copy2(aar_src, latest_aar)
    shutil.copy2(core_jar_src, versioned_jar)
    shutil.copy2(core_jar_src, latest_jar)

    versioned_zip = out_dir / f"saas-agent-android-sdk-{version}.zip"
    latest_zip = out_dir / "saas-agent-android-sdk-latest.zip"
    _write_android_zip(versioned_zip, f"saas-agent-android-sdk-{version}", android_dir, maven_dir, version)
    _write_android_zip(latest_zip, "saas-agent-android-sdk", android_dir, maven_dir, version)

    zip_sha = _sha256_file(latest_zip)
    aar_sha = _sha256_file(latest_aar)
    jar_sha = _sha256_file(latest_jar)
    meta: dict[str, Any] = {
        "group_id": ANDROID_GROUP_ID,
        "artifacts": list(ANDROID_ARTIFACTS),
        "version": version,
        "license": "Apache-2.0",
        "maven_repo_url": f"{base_url}/android/maven",
        "latest_zip_url": f"{base_url}/android/{latest_zip.name}",
        "latest_aar_url": f"{base_url}/android/{latest_aar.name}",
        "latest_core_jar_url": f"{base_url}/android/{latest_jar.name}",
        "versioned_zip_url": f"{base_url}/android/{versioned_zip.name}",
        "zip_sha256": zip_sha,
        "aar_sha256": aar_sha,
        "core_jar_sha256": jar_sha,
        "updated_at": _utc_now_iso(),
    }
    _write_json(out_dir / "latest.json", meta)
    print(f"[android] Staged Maven repo, AAR/JAR, and ZIP bundles (version={version})")
    return meta


def _write_swift_zip(zip_path: pathlib.Path, top_dir: str, swift_dir: pathlib.Path) -> None:
    included_roots = ("Package.swift", "README.md", "INTEGRATION.md", "LICENSE", "Sources", "Tests")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for entry in included_roots:
            target = swift_dir / entry
            if not target.exists():
                continue
            if target.is_file():
                zf.write(target, arcname=f"{top_dir}/{entry}")
            else:
                for item in sorted(target.rglob("*")):
                    if not item.is_file():
                        continue
                    rel_parts = item.relative_to(swift_dir).parts
                    if any(part in SWIFT_EXCLUDED_DIRS for part in rel_parts[:-1]):
                        continue
                    if item.name in SWIFT_EXCLUDED_NAMES:
                        continue
                    rel_posix = item.relative_to(swift_dir).as_posix()
                    zf.write(item, arcname=f"{top_dir}/{rel_posix}")


def _stage_swift(
    repo_root: pathlib.Path,
    staging_root: pathlib.Path,
    base_url: str,
    *,
    skip_tests: bool,
    swift_version_override: str | None,
) -> dict[str, Any]:
    swift_dir = repo_root / "sdk" / "swift"
    out_dir = staging_root / "swift"
    out_dir.mkdir(parents=True, exist_ok=True)
    version = _read_swift_version(swift_dir, swift_version_override)

    print(f"[swift] Packaging SaasAgentSDK {version} ...")
    if not skip_tests:
        docker_exe = shutil.which("docker.exe") or shutil.which("docker")
        if not docker_exe:
            raise RuntimeError(
                "Docker executable not found for Swift tests. Start Docker or pass --skip-tests."
            )
        run_cmd(
            [
                docker_exe,
                "run",
                "--rm",
                "-v",
                f"{swift_dir.resolve()}:/workspace",
                "-w",
                "/workspace",
                "swift:6.0",
                "swift",
                "test",
                "--build-path",
                "/tmp/build",
            ],
            cwd=repo_root,
            capture=False,
        )
    else:
        print("[swift] Skipping tests (--skip-tests).")

    versioned_zip = out_dir / f"saas-agent-swift-sdk-{version}.zip"
    latest_zip = out_dir / "saas-agent-swift-sdk-latest.zip"
    _write_swift_zip(versioned_zip, f"SaasAgentSDK-{version}", swift_dir)
    _write_swift_zip(latest_zip, "SaasAgentSDK", swift_dir)

    digest = _sha256_file(latest_zip)
    meta: dict[str, Any] = {
        "name": "SaasAgentSDK",
        "version": version,
        "license": "Apache-2.0",
        "latest_zip_url": f"{base_url}/swift/{latest_zip.name}",
        "versioned_zip_url": f"{base_url}/swift/{versioned_zip.name}",
        "sha256": digest,
        "updated_at": _utc_now_iso(),
    }
    _write_json(out_dir / "latest.json", meta)
    print(f"[swift] Staged {versioned_zip.name} and {latest_zip.name} (sha256={digest[:12]}...)")
    return meta


def _build_remote_apply_script(
    remote_sdk_dir: str,
    remote_tar: str,
    selected_sdks: list[str],
    published_versions: dict[str, str],
) -> str:
    cfg = {
        "remote_sdk_dir": remote_sdk_dir,
        "remote_tar": remote_tar,
        "selected_sdks": selected_sdks,
        "published_versions": published_versions,
        "all_sdks": list(ALL_SDKS),
        "android_group_path": ANDROID_GROUP_PATH,
        "android_artifacts": list(ANDROID_ARTIFACTS),
        "python_package_name": PYTHON_PACKAGE_NAME,
        "python_dist_prefix": PYTHON_DIST_PREFIX,
    }
    return f"""
import datetime as dt
import hashlib
import html
import json
import os
import pathlib
import re
import shutil
import tarfile

cfg = json.loads({json.dumps(json.dumps(cfg))})
root = pathlib.Path(cfg["remote_sdk_dir"]).resolve()
root.mkdir(parents=True, exist_ok=True)
remote_tar = pathlib.Path(cfg["remote_tar"])
selected = set(cfg["selected_sdks"])
published_versions = cfg["published_versions"]

def is_under_root(path_obj):
    try:
        path_obj.relative_to(root)
        return True
    except ValueError:
        return False

def sha256_file(path_obj):
    h = hashlib.sha256()
    with path_obj.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def version_sort_key(ver):
    parts = []
    for token in re.split(r"[.+-]", ver):
        if token.isdigit():
            parts.append((0, int(token), ""))
        else:
            parts.append((1, 0, token))
    return tuple(parts)

def write_sha256sums(directory, files):
    lines = []
    seen = set()
    for p in files:
        if p.is_file() and p.name not in seen:
            seen.add(p.name)
            lines.append(f"{{sha256_file(p)}}  {{p.name}}")
    (directory / "SHA256SUMS.txt").write_text("\\n".join(lines) + "\\n", encoding="utf-8")

try:
    with tarfile.open(remote_tar, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isreg():
                raise RuntimeError(f"Refusing non-regular archive member: {{member.name}}")
            rel = pathlib.PurePosixPath(member.name)
            if rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 2:
                raise RuntimeError(f"Refusing unsafe archive member: {{member.name}}")
            if rel.parts[0] not in selected:
                raise RuntimeError(f"Refusing unexpected SDK subdir: {{member.name}}")
            dest = (root / rel.as_posix()).resolve()
            if not is_under_root(dest):
                raise RuntimeError(f"Path traversal blocked: {{member.name}}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise RuntimeError(f"Unable to extract member: {{member.name}}")
            with src_fh, dest.open("wb") as out_fh:
                shutil.copyfileobj(src_fh, out_fh)

    # Regenerate typescript/SHA256SUMS.txt
    ts_dir = root / "typescript"
    if ts_dir.is_dir():
        ts_files = []
        latest_tgz = ts_dir / "saas-agent-sdk-latest.tgz"
        if latest_tgz.is_file():
            ts_files.append(latest_tgz)
        ts_files.extend(sorted(p for p in ts_dir.glob("saas-agent-sdk-*.tgz") if p.name != "saas-agent-sdk-latest.tgz"))
        write_sha256sums(ts_dir, ts_files)

    # Regenerate python/simple/ (PEP 503) and python/SHA256SUMS.txt
    py_dir = root / "python"
    if py_dir.is_dir():
        prefix = cfg["python_dist_prefix"]
        pkg_name = cfg["python_package_name"]
        dist_files = sorted(
            p for p in py_dir.iterdir()
            if p.is_file() and p.name.startswith(prefix + "-") and (p.name.endswith(".whl") or p.name.endswith(".tar.gz"))
        )
        simple_dir = py_dir / "simple"
        pkg_simple_dir = simple_dir / pkg_name
        pkg_simple_dir.mkdir(parents=True, exist_ok=True)
        root_index = (
            "<!DOCTYPE html>\\n"
            "<html>\\n"
            "<head><meta name=\\"pypi:repository-version\\" content=\\"1.1\\"><title>Simple Index</title></head>\\n"
            "<body>\\n"
            f'<a href="{{html.escape(pkg_name)}}/">{{html.escape(pkg_name)}}</a><br>\\n'
            "</body>\\n"
            "</html>\\n"
        )
        (simple_dir / "index.html").write_text(root_index, encoding="utf-8")

        link_lines = []
        for dist_file in dist_files:
            digest = sha256_file(dist_file)
            fname = html.escape(dist_file.name)
            href = html.escape(f"../../{{dist_file.name}}#sha256={{digest}}", quote=True)
            link_lines.append(
                f'<a href="{{href}}" data-requires-python="&gt;=3.11">{{fname}}</a><br>'
            )
        pkg_index = (
            "<!DOCTYPE html>\\n"
            "<html>\\n"
            f"<head><meta name=\\"pypi:repository-version\\" content=\\"1.1\\"><title>Links for {{html.escape(pkg_name)}}</title></head>\\n"
            "<body>\\n"
            f"<h1>Links for {{html.escape(pkg_name)}}</h1>\\n"
            + "\\n".join(link_lines)
            + "\\n</body>\\n"
            "</html>\\n"
        )
        (pkg_simple_dir / "index.html").write_text(pkg_index, encoding="utf-8")

        py_sum_files = []
        latest_py = py_dir / "saas-agent-python-sdk-latest.tar.gz"
        if latest_py.is_file():
            py_sum_files.append(latest_py)
        py_sum_files.extend(dist_files)
        write_sha256sums(py_dir, py_sum_files)

    # Regenerate android/maven/.../maven-metadata*.xml and android/SHA256SUMS.txt
    android_dir = root / "android"
    if android_dir.is_dir():
        maven_root = android_dir / "maven" / cfg["android_group_path"]
        last_updated = dt.datetime.now(dt.UTC).strftime("%Y%m%d%H%M%S")
        for artifact_id in cfg["android_artifacts"]:
            art_dir = maven_root / artifact_id
            if not art_dir.is_dir():
                continue
            versions = sorted(
                (p.name for p in art_dir.iterdir() if p.is_dir() and any(p.iterdir())),
                key=version_sort_key,
            )
            if not versions:
                continue
            preferred = published_versions.get("android")
            latest_ver = preferred if preferred in versions else versions[-1]
            ver_xml = "\\n".join(f"      <version>{{html.escape(v)}}</version>" for v in versions)
            meta_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>\\n'
                "<metadata>\\n"
                "  <groupId>com.saasagent.sdk</groupId>\\n"
                f"  <artifactId>{{html.escape(artifact_id)}}</artifactId>\\n"
                "  <versioning>\\n"
                f"    <latest>{{html.escape(latest_ver)}}</latest>\\n"
                f"    <release>{{html.escape(latest_ver)}}</release>\\n"
                "    <versions>\\n"
                f"{{ver_xml}}\\n"
                "    </versions>\\n"
                f"    <lastUpdated>{{last_updated}}</lastUpdated>\\n"
                "  </versioning>\\n"
                "</metadata>\\n"
            )
            (art_dir / "maven-metadata.xml").write_text(meta_xml, encoding="utf-8")
            (art_dir / "maven-metadata-local.xml").write_text(meta_xml, encoding="utf-8")

        android_sum_files = []
        for fixed_name in (
            "saas-agent-android-sdk-latest.zip",
            "saas-agent-android-latest.aar",
            "saas-agent-core-latest.jar",
        ):
            p = android_dir / fixed_name
            if p.is_file():
                android_sum_files.append(p)
        android_sum_files.extend(
            sorted(
                p for p in android_dir.iterdir()
                if p.is_file()
                and p.name not in {{
                    "saas-agent-android-sdk-latest.zip",
                    "saas-agent-android-latest.aar",
                    "saas-agent-core-latest.jar",
                }}
                and p.suffix in {{".zip", ".aar", ".jar"}}
            )
        )
        write_sha256sums(android_dir, android_sum_files)

    # Regenerate swift/SHA256SUMS.txt
    swift_dir = root / "swift"
    if swift_dir.is_dir():
        swift_sum_files = []
        latest_swift = swift_dir / "saas-agent-swift-sdk-latest.zip"
        if latest_swift.is_file():
            swift_sum_files.append(latest_swift)
        swift_sum_files.extend(
            sorted(p for p in swift_dir.glob("saas-agent-swift-sdk-*.zip") if p.name != "saas-agent-swift-sdk-latest.zip")
        )
        write_sha256sums(swift_dir, swift_sum_files)

    # Aggregate top-level manifest.json
    sdks_manifest = {{}}
    for name in cfg["all_sdks"]:
        meta_file = root / name / "latest.json"
        if meta_file.is_file():
            sdks_manifest[name] = json.loads(meta_file.read_text(encoding="utf-8"))
    manifest = {{
        "updated_at": dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "sdks": sdks_manifest,
    }}
    (root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\\n",
        encoding="utf-8",
    )

    # Ensure nginx-readable permissions across the SDK tree
    os.chmod(root, 0o755)
    for dirpath, dirnames, filenames in os.walk(root):
        dp = pathlib.Path(dirpath)
        os.chmod(dp, 0o755)
        for fname in filenames:
            os.chmod(dp / fname, 0o644)

    print("REMOTE_PUBLISH_OK")
finally:
    remote_tar.unlink(missing_ok=True)
"""


def _http_get_bytes(url: str, timeout: float = 30.0) -> tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "saasagent-publish-sdks/1.0", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _verify_live_urls(base_url: str, selected_sdks: list[str], metas: dict[str, dict[str, Any]]) -> None:
    print(f"[verify] Checking live HTTPS endpoints under {base_url} ...")
    checks: list[tuple[str, str | None]] = [
        (f"{base_url}/manifest.json", None),
    ]
    if "typescript" in selected_sdks:
        checks.extend([
            (f"{base_url}/typescript/latest.json", None),
            (f"{base_url}/typescript/SHA256SUMS.txt", None),
            (f"{base_url}/typescript/saas-agent-sdk-latest.tgz", metas["typescript"]["sha256"]),
        ])
    if "python" in selected_sdks:
        checks.extend([
            (f"{base_url}/python/latest.json", None),
            (f"{base_url}/python/SHA256SUMS.txt", None),
            (f"{base_url}/python/simple/", None),
            (f"{base_url}/python/simple/{PYTHON_PACKAGE_NAME}/", None),
            (
                f"{base_url}/python/saas-agent-python-sdk-latest.tar.gz",
                metas["python"]["sdist_sha256"],
            ),
        ])
    if "android" in selected_sdks:
        checks.extend([
            (f"{base_url}/android/latest.json", None),
            (f"{base_url}/android/SHA256SUMS.txt", None),
            (
                f"{base_url}/android/maven/{ANDROID_GROUP_PATH}/saas-agent-android/maven-metadata.xml",
                None,
            ),
            (
                f"{base_url}/android/maven/{ANDROID_GROUP_PATH}/saas-agent-core/maven-metadata.xml",
                None,
            ),
            (
                f"{base_url}/android/saas-agent-android-sdk-latest.zip",
                metas["android"]["zip_sha256"],
            ),
            (
                f"{base_url}/android/saas-agent-android-latest.aar",
                metas["android"]["aar_sha256"],
            ),
            (
                f"{base_url}/android/saas-agent-core-latest.jar",
                metas["android"]["core_jar_sha256"],
            ),
        ])
    if "swift" in selected_sdks:
        checks.extend([
            (f"{base_url}/swift/latest.json", None),
            (f"{base_url}/swift/SHA256SUMS.txt", None),
            (
                f"{base_url}/swift/saas-agent-swift-sdk-latest.zip",
                metas["swift"]["sha256"],
            ),
        ])

    for url, expected_sha in checks:
        status, body = _http_get_bytes(url)
        if status != 200:
            raise RuntimeError(f"Verification failed for {url}: HTTP {status}")
        if expected_sha is not None:
            actual_sha = hashlib.sha256(body).hexdigest()
            if actual_sha != expected_sha:
                raise RuntimeError(
                    f"SHA-256 mismatch for {url}: expected {expected_sha}, got {actual_sha}"
                )
            print(f"  [OK] {url} (200, {len(body)} bytes, sha256={actual_sha[:12]}...)")
        else:
            print(f"  [OK] {url} (200, {len(body)} bytes)")


def _parse_selected_sdks(raw: str) -> list[str]:
    if raw.strip().lower() == "all":
        return list(ALL_SDKS)
    chosen: list[str] = []
    for item in raw.split(","):
        name = item.strip().lower()
        if not name:
            continue
        if name not in ALL_SDKS:
            raise SystemExit(
                f"Unknown SDK {name!r}. Valid values: all, or comma-separated subset of {', '.join(ALL_SDKS)}."
            )
        if name not in chosen:
            chosen.append(name)
    if not chosen:
        raise SystemExit("No SDKs selected.")
    return chosen


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build, package, upload, and verify self-hosted client SDKs over SSH."
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"SSH host alias (default: {DEFAULT_HOST})",
    )
    parser.add_argument(
        "--remote-sdk-dir",
        default=DEFAULT_REMOTE_SDK_DIR,
        help=f"Remote SDK root directory (default: {DEFAULT_REMOTE_SDK_DIR})",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Public HTTPS base URL for SDK downloads (default: {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--sdks",
        default="all",
        help="Comma-separated SDKs to publish (typescript,python,android,swift) or 'all'.",
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="Skip running SDK test suites before packaging.",
    )
    parser.add_argument(
        "--swift-version",
        default=None,
        help="Override Swift SDK version (defaults to sdk/swift/VERSION or 0.1.0).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and package locally without uploading to the remote server.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = parse_args(argv)
    selected_sdks = _parse_selected_sdks(args.sdks)
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    base_url = args.base_url.rstrip("/")
    remote_sdk_dir = args.remote_sdk_dir.rstrip("/")

    with tempfile.TemporaryDirectory(prefix="saasagent_sdk_stage_") as tmp:
        staging_root = pathlib.Path(tmp) / "stage"
        staging_root.mkdir(parents=True, exist_ok=True)
        metas: dict[str, dict[str, Any]] = {}

        if "typescript" in selected_sdks:
            metas["typescript"] = _stage_typescript(
                repo_root, staging_root, base_url, skip_tests=args.skip_tests
            )
        if "python" in selected_sdks:
            metas["python"] = _stage_python(
                repo_root, staging_root, base_url, skip_tests=args.skip_tests
            )
        if "android" in selected_sdks:
            metas["android"] = _stage_android(
                repo_root, staging_root, base_url, skip_tests=args.skip_tests
            )
        if "swift" in selected_sdks:
            metas["swift"] = _stage_swift(
                repo_root,
                staging_root,
                base_url,
                skip_tests=args.skip_tests,
                swift_version_override=args.swift_version,
            )

        staged_files = sorted(
            p.relative_to(staging_root).as_posix()
            for p in staging_root.rglob("*")
            if p.is_file()
        )
        print(f"[stage] Prepared {len(staged_files)} file(s) for {', '.join(selected_sdks)}.")
        if args.dry_run:
            for rel in staged_files:
                size_kb = (staging_root / rel).stat().st_size / 1024.0
                print(f"  - {rel} ({size_kb:.1f} KiB)")
            print("Dry-run complete. No remote files were modified.")
            return 0

        local_tar = pathlib.Path(tmp) / "sdks.tar.gz"
        with tarfile.open(local_tar, "w:gz") as tf:
            for rel in staged_files:
                tf.add(staging_root / rel, arcname=rel, recursive=False)
        size_kb = local_tar.stat().st_size / 1024.0
        remote_tar = f"/tmp/saasagent_sdk_publish_{os.getpid()}_{int(time.time())}.tar.gz"
        print(f"[upload] Uploading {len(staged_files)} file(s) ({size_kb:.1f} KiB) -> {args.host}:{remote_tar}")
        run_cmd(["scp", str(local_tar), f"{args.host}:{remote_tar}"])

        published_versions = {name: str(meta["version"]) for name, meta in metas.items()}
        remote_script = _build_remote_apply_script(
            remote_sdk_dir, remote_tar, selected_sdks, published_versions
        )
        proc = run_cmd(["ssh", args.host, shlex.quote("python3"), "-"], input_text=remote_script)
        out = _decode(proc.stdout).strip()
        if out:
            for line in out.splitlines():
                print(f"[remote] {line}")

    _verify_live_urls(base_url, selected_sdks, metas)
    print("SDK publish completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
