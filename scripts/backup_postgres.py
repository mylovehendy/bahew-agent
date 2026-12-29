"""PostgreSQL backup and restore utility using only the Python standard library.

Reads `SAAS_AGENT_DATABASE_URL` (or `--database-url`), passes database password via
the `PGPASSWORD` environment variable so secrets never appear in argv or logs,
writes a `.sha256` checksum file alongside each custom-format dump, and supports
retention pruning of old backup files.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from typing import Optional
from urllib.parse import unquote, urlparse


@dataclass(frozen=True)
class PostgresConnectionInfo:
    host: str
    port: int
    user: str
    password: str
    database: str


def parse_postgres_connection_url(raw_url: str) -> PostgresConnectionInfo:
    """Parse a SQLAlchemy or libpq PostgreSQL URL into connection fields."""
    url = (raw_url or "").strip()
    if url.startswith("postgresql+asyncpg://"):
        url = "postgresql://" + url[len("postgresql+asyncpg://") :]
    elif url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    parsed = urlparse(url)
    if parsed.scheme != "postgresql":
        raise ValueError(f"Unsupported PostgreSQL URL scheme: {parsed.scheme!r}")
    database = unquote(parsed.path.lstrip("/"))
    if not database:
        raise ValueError("PostgreSQL URL must include a database name")
    return PostgresConnectionInfo(
        host=parsed.hostname or "127.0.0.1",
        port=int(parsed.port or 5432),
        user=unquote(parsed.username or "postgres"),
        password=unquote(parsed.password or ""),
        database=database,
    )


def build_pg_dump_command(
    conn: PostgresConnectionInfo,
    output_file: Path,
) -> list[str]:
    """Build a `pg_dump` argv list without embedding any password."""
    return [
        "pg_dump",
        "--format=custom",
        "--no-owner",
        "--no-privileges",
        "-h",
        conn.host,
        "-p",
        str(conn.port),
        "-U",
        conn.user,
        "-d",
        conn.database,
        "-f",
        str(output_file),
    ]


def build_pg_restore_command(
    conn: PostgresConnectionInfo,
    input_file: Path,
) -> list[str]:
    """Build a `pg_restore` argv list without embedding any password."""
    return [
        "pg_restore",
        "--no-owner",
        "--no-privileges",
        "-h",
        conn.host,
        "-p",
        str(conn.port),
        "-U",
        conn.user,
        "-d",
        conn.database,
        str(input_file),
    ]


def compute_sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prune_old_backups(
    output_dir: Path,
    retain_days: int,
    *,
    now: Optional[datetime] = None,
) -> list[Path]:
    """Remove `.dump` (and sibling `.sha256`) files older than `retain_days`."""
    if retain_days <= 0 or not output_dir.exists():
        return []
    ref_time = now or datetime.now(timezone.utc)
    cutoff_ts = (ref_time - timedelta(days=retain_days)).timestamp()
    removed: list[Path] = []
    for dump_file in sorted(output_dir.glob("*.dump")):
        if dump_file.stat().st_mtime < cutoff_ts:
            dump_file.unlink(missing_ok=True)
            removed.append(dump_file)
            checksum_file = dump_file.with_suffix(dump_file.suffix + ".sha256")
            if checksum_file.exists():
                checksum_file.unlink(missing_ok=True)
                removed.append(checksum_file)
    return removed


def _child_env(conn: PostgresConnectionInfo) -> dict[str, str]:
    env = dict(os.environ)
    if conn.password:
        env["PGPASSWORD"] = conn.password
    return env


def _cmd_backup(args: argparse.Namespace) -> int:
    conn = parse_postgres_connection_url(args.database_url)
    output_dir = Path(args.output_dir)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dump_path = output_dir / f"{conn.database}_{timestamp}.dump"
    checksum_path = dump_path.with_suffix(dump_path.suffix + ".sha256")
    cmd = build_pg_dump_command(conn, dump_path)
    if args.dry_run:
        print("DRY RUN:", " ".join(cmd))
        print(f"DRY RUN checksum: {checksum_path}")
        return 0
    output_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(cmd, env=_child_env(conn), check=True)
    digest = compute_sha256_file(dump_path)
    checksum_path.write_text(f"{digest}  {dump_path.name}\n", encoding="utf-8")
    removed = prune_old_backups(output_dir, args.retain_days)
    print(f"Backup written: {dump_path} (sha256={digest}, pruned={len(removed)})")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    conn = parse_postgres_connection_url(args.database_url)
    input_path = Path(args.input)
    if not input_path.is_file():
        print(f"Backup file not found: {input_path}", file=sys.stderr)
        return 1
    if args.verify_checksum:
        checksum_path = input_path.with_suffix(input_path.suffix + ".sha256")
        if not checksum_path.is_file():
            print(f"Checksum file not found: {checksum_path}", file=sys.stderr)
            return 1
        expected = checksum_path.read_text(encoding="utf-8").strip().split()[0]
        actual = compute_sha256_file(input_path)
        if actual != expected:
            print(f"Checksum mismatch: expected={expected} actual={actual}", file=sys.stderr)
            return 1
    cmd = build_pg_restore_command(conn, input_path)
    if args.dry_run:
        print("DRY RUN:", " ".join(cmd))
        return 0
    subprocess.run(cmd, env=_child_env(conn), check=True)
    print(f"Restore completed from: {input_path}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="PostgreSQL backup/restore utility")
    parser.add_argument(
        "--database-url",
        default=os.getenv("SAAS_AGENT_DATABASE_URL", ""),
        help="PostgreSQL connection URL (defaults to SAAS_AGENT_DATABASE_URL)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_backup = sub.add_parser("backup", help="Create a custom-format pg_dump backup")
    p_backup.add_argument("--output-dir", required=True, help="Directory to store backups")
    p_backup.add_argument("--retain-days", type=int, default=14, help="Days to retain old dumps")
    p_backup.add_argument("--dry-run", action="store_true", help="Print command without running")
    p_backup.set_defaults(func=_cmd_backup)

    p_restore = sub.add_parser("restore", help="Restore a custom-format pg_dump backup")
    p_restore.add_argument("--input", required=True, help="Path to .dump file")
    p_restore.add_argument("--verify-checksum", action="store_true", help="Verify sibling .sha256")
    p_restore.add_argument("--dry-run", action="store_true", help="Print command without running")
    p_restore.set_defaults(func=_cmd_restore)

    args = parser.parse_args(argv)
    if not args.database_url:
        print("SAAS_AGENT_DATABASE_URL or --database-url is required", file=sys.stderr)
        return 2
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
