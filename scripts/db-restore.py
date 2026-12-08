#!/usr/bin/env python3
"""
db-restore.py — Restore Cloud SQL databases from a local backup.

Reads dumps produced by db-backup.py and restores them via psql into
the Cloud SQL instance exposed on 127.0.0.1 by the Cloud SQL proxy (DB_PORT
is required: `scripts/cloud-sql-proxy.py port` prints the proxy's).

WARNING: This DROP + RECREATEs each database. Use only on a fresh Cloud SQL
instance or when you intentionally want to overwrite existing data.

Prerequisites:
    - Cloud SQL proxy running:  python scripts/cloud-sql-proxy.py start
    - psql installed:           comes with PostgreSQL client tools
    - DB admin credentials:     DB_USER must have CREATEDB privilege
                                (sipp_app does; postgres user is safest)

Usage:
    # List available backups
    python scripts/db-restore.py --list

    # Restore the most recent backup
    python scripts/db-restore.py --latest

    # Restore a specific backup directory
    python scripts/db-restore.py --backup backups/2026-06-02_143000

    # Restore specific databases only
    python scripts/db-restore.py --backup backups/2026-06-02_143000 --db om_db ar_db

    # Restore as postgres superuser (recommended for DROP/CREATE)
    python scripts/db-restore.py --latest --admin-user postgres
"""

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config_loader import tenant_project_id  # noqa: E402

DATABASES = ["om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"]

DB_HOST      = os.environ.get("DB_HOST", "127.0.0.1")
DB_PORT      = os.environ.get("DB_PORT", "")
DB_USER      = os.environ.get("DB_USER", "sipp_app")
DB_PASSWORD  = os.environ.get("DB_PASSWORD", "")

def _resolve_password() -> str:
    if DB_PASSWORD:
        return DB_PASSWORD
    try:
        from google.cloud import secretmanager
        project_id = os.environ.get("PROJECT_ID") or tenant_project_id()
        client = secretmanager.SecretManagerServiceClient()
        name   = f"projects/{project_id}/secrets/db-password/versions/latest"
        resp   = client.access_secret_version(request={"name": name})
        return resp.payload.data.decode("utf-8").strip()
    except Exception:
        pass
    import getpass
    return getpass.getpass("  DB password: ")

def _list_backups(backups_root: Path) -> list[Path]:
    if not backups_root.exists():
        return []
    dirs = sorted(
        [d for d in backups_root.iterdir()
         if d.is_dir() and (d / "manifest.json").exists()],
        reverse=True,
    )
    return dirs

def _read_manifest(backup_dir: Path) -> dict:
    mp = backup_dir / "manifest.json"
    if not mp.exists():
        return {}
    return json.loads(mp.read_text(encoding="utf-8"))

def _ensure_admin_membership(admin_user: str, password: str, host: str, port: str) -> None:
    """GRANT sipp_app TO <admin> — required on Cloud SQL, where `postgres` is
    cloudsqlsuperuser, NOT a superuser. A dump that runs `ALTER TABLE ... OWNER
    TO sipp_app` mid-restore leaves the admin unable to COPY into that table:
    on the 2026-08-14 rebuild this silently restored 22 tables EMPTY while the
    run printed OK per database. Must run for --no-drop restores too, which is
    exactly the path that used to skip it (the grant lived only in
    _drop_create_db). Best-effort — harmless when already granted or local."""
    psql = shutil.which("psql")
    if not psql:
        return
    env = os.environ.copy()
    env["PGPASSWORD"] = password
    subprocess.run(
        [psql, f"--host={host}", f"--port={port}",
         f"--username={admin_user}", "--dbname=postgres",
         "--no-password", "-c", f"GRANT sipp_app TO {admin_user};"],
        env=env, capture_output=True, text=True,
    )


def _drop_create_db(db_name: str, admin_user: str, password: str, host: str, port: str) -> bool:
    """Drop and recreate the target database (connects to postgres maintenance db)."""
    psql = shutil.which("psql")
    if not psql:
        print("  ERROR: psql not found in PATH", file=sys.stderr)
        return False

    env = os.environ.copy()
    env["PGPASSWORD"] = password

    def _admin(stmt):
        return subprocess.run(
            [psql, f"--host={host}", f"--port={port}",
             f"--username={admin_user}", "--dbname=postgres",
             "--no-password", "-c", stmt],
            env=env, capture_output=True, text=True,
        )

    # Cloud SQL: databases are often owned by the app role; the admin user can
    # only DROP them after inheriting that role (cloudsqlsuperuser is not a
    # real superuser). Best-effort — harmless when already granted/local.
    _admin(f"GRANT sipp_app TO {admin_user};")
    _admin(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
           f"WHERE datname='{db_name}' AND pid<>pg_backend_pid();")

    r = _admin(f"DROP DATABASE IF EXISTS {db_name};")
    if r.returncode != 0:
        # 2026-06-12 incident: a swallowed DROP failure made the restore APPEND
        # onto the old database (doubled rows). Drop failures are FATAL.
        print(f"  ERROR: DROP {db_name} failed → {r.stderr.strip()[:200]}")
        return False
    r = _admin(f"CREATE DATABASE {db_name} ENCODING 'UTF8';")
    if r.returncode != 0:
        print(f"  ERROR: CREATE {db_name} failed → {r.stderr.strip()[:200]}")
        return False

    return True

def _restore_db(db_name: str, dump_file: Path, user: str, password: str,
                host: str, port: str) -> dict:
    """Restore one database from a dump file. Returns {ok, duration_s, error}."""
    psql = shutil.which("psql")
    if not psql:
        return {"ok": False, "error": "psql not found in PATH"}

    env = os.environ.copy()
    env["PGPASSWORD"] = password

    t0 = time.perf_counter()

    # Decompress if needed
    if dump_file.suffix == ".gz":
        with gzip.open(dump_file, "rb") as f_in:
            sql_bytes = f_in.read()
        # pg_dump 18 emits \restrict/\unrestrict guards and
        # SET transaction_timeout — both abort psql against PG 15 servers
        sql_bytes = b"\n".join(
            ln for ln in sql_bytes.split(b"\n")
            if not ln.startswith(b"\\restrict")
            and not ln.startswith(b"\\unrestrict")
            and not ln.startswith(b"SET transaction_timeout")
        )
        with tempfile.NamedTemporaryFile(suffix=".sql", delete=False) as tmp:
            tmp.write(sql_bytes)
            sql_path = Path(tmp.name)
    else:
        sql_path = dump_file

    try:
        result = subprocess.run(
            [psql, f"--host={host}", f"--port={port}",
             f"--username={user}", f"--dbname={db_name}",
             "--no-password", "--echo-errors",
             "-f", str(sql_path)],
            env=env, capture_output=True, text=True,
        )
    finally:
        if dump_file.suffix == ".gz":
            sql_path.unlink(missing_ok=True)

    duration = time.perf_counter() - t0
    if result.returncode != 0:
        return {"ok": False, "error": result.stderr[-500:], "duration_s": round(duration, 1)}
    return {"ok": True, "duration_s": round(duration, 1)}

def _verify_counts(db_name: str, user: str, password: str, expected: dict) -> list[str]:
    """Compare actual row counts against manifest snapshot. Returns list of warnings."""
    warnings = []
    try:
        import psycopg2
        conn = psycopg2.connect(host=DB_HOST, port=DB_PORT, user=user,
                                password=password, dbname=db_name)
        cur  = conn.cursor()
        cur.execute("""
            SELECT schemaname || '.' || relname, n_live_tup
            FROM pg_stat_user_tables ORDER BY 1
        """)
        actual = dict(cur.fetchall())
        conn.close()
        for tbl, exp_n in expected.items():
            act_n = actual.get(tbl, "missing")
            if act_n == "missing":
                warnings.append(f"  WARN: table {tbl} not found after restore")
            elif isinstance(act_n, int) and act_n < exp_n * 0.9:
                warnings.append(f"  WARN: {tbl} has {act_n} rows (expected ~{exp_n})")
    except Exception as e:
        warnings.append(f"  WARN: count verification failed: {e}")
    return warnings

def main():
    parser = argparse.ArgumentParser(description="Restore Cloud SQL databases from backup")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--backup", metavar="DIR",
                       help="Path to backup directory produced by db-backup.py")
    group.add_argument("--latest", action="store_true",
                       help="Use the most recent backup in ./backups/")
    group.add_argument("--list",   action="store_true",
                       help="List available backups and exit")
    parser.add_argument("--db",          nargs="+", default=None,
                        help="Restore specific databases only (default: all in backup)")
    parser.add_argument("--admin-user",  default=DB_USER,
                        help=f"PostgreSQL user for DROP/CREATE (default: {DB_USER})")
    parser.add_argument("--no-drop",     action="store_true",
                        help="Skip DROP/CREATE — restore into existing database (may fail on conflicts)")
    parser.add_argument("--backups-dir", default=str(ROOT / "backups"),
                        help="Parent directory containing backups (default: ./backups)")
    args = parser.parse_args()
    # No default port: 127.0.0.1:5432 may be the production proxy, the DR
    # copy or nothing at all. Name it (db.connection.require_db_port).
    from db.connection import require_db_port
    try:
        require_db_port()
    except RuntimeError as exc:
        sys.exit(f"ERROR: {exc}")

    backups_root = Path(args.backups_dir)

    # ── List mode ─────────────────────────────────────────────────────────────
    if args.list:
        dirs = _list_backups(backups_root)
        if not dirs:
            print(f"No backups found in {backups_root}")
            sys.exit(0)
        print(f"\nAvailable backups in {backups_root}:\n")
        for d in dirs:
            m    = _read_manifest(d)
            dbs  = list(m.get("databases", {}).keys())
            ok   = all(v.get("ok") for v in m.get("databases", {}).values())
            size = sum(v.get("size_bytes", 0) for v in m.get("databases", {}).values()) / 1_048_576
            print(f"  {d.name}  {'OK' if ok else 'PARTIAL'}  {size:.1f} MB  {dbs}")
        print()
        sys.exit(0)

    # ── Resolve backup directory ──────────────────────────────────────────────
    if args.latest:
        dirs = _list_backups(backups_root)
        if not dirs:
            print(f"ERROR: No backups found in {backups_root}", file=sys.stderr)
            sys.exit(1)
        backup_dir = dirs[0]
    else:
        backup_dir = Path(args.backup)

    if not backup_dir.exists():
        print(f"ERROR: Backup directory not found: {backup_dir}", file=sys.stderr)
        sys.exit(1)

    manifest   = _read_manifest(backup_dir)
    db_results = manifest.get("databases", {})
    to_restore = args.db or list(db_results.keys()) or DATABASES

    password = _resolve_password()

    print(f"\n{'='*60}")
    print("  SIPP Database Restore")
    print(f"  Backup : {backup_dir.name}")
    print(f"  Target : {DB_HOST}:{DB_PORT} (via Cloud SQL proxy)")
    print(f"  DBs    : {', '.join(to_restore)}")
    if not args.no_drop:
        print("  Mode   : DROP + CREATE + RESTORE (destructive)")
    else:
        print("  Mode   : Restore into existing databases")
    print(f"{'='*60}\n")

    if not args.no_drop:
        confirm = input("  This will DESTROY existing data. Type 'yes' to continue: ").strip()
        if confirm.lower() != "yes":
            print("  Aborted.")
            sys.exit(0)
        print()

    # Runs for BOTH modes — see the docstring for the --no-drop half-restore.
    _ensure_admin_membership(args.admin_user, password, DB_HOST, DB_PORT)

    all_ok = True
    for db_name in to_restore:
        # Find dump file
        dump_file = None
        for ext in [".sql.gz", ".sql"]:
            candidate = backup_dir / f"{db_name}{ext}"
            if candidate.exists():
                dump_file = candidate
                break

        if not dump_file:
            print(f"  SKIP {db_name} — no dump file found in backup")
            continue

        # Drop + create
        if not args.no_drop:
            print(f"  Recreating {db_name} ...", end="", flush=True)
            _drop_create_db(db_name, args.admin_user, password, DB_HOST, DB_PORT)
            print(" done")

        # Restore
        print(f"  Restoring {db_name} ({dump_file.name}) ...", end="", flush=True)
        result = _restore_db(db_name, dump_file, args.admin_user, password, DB_HOST, DB_PORT)

        if result["ok"]:
            print(f"  OK  ({result['duration_s']}s)")
            # Verify row counts
            expected = db_results.get(db_name, {}).get("row_counts", {})
            warnings = _verify_counts(db_name, args.admin_user, password, expected)
            for w in warnings:
                print(w)
        else:
            print(f"  FAIL\n    {result.get('error', '')[:300]}")
            all_ok = False

    # A restore recreates tables owned by the restoring (admin) user, which wipes
    # the app user's grants. Re-assert them so the dashboard/agents can read the
    # data again. Idempotent; non-fatal so a grant hiccup doesn't mask a good restore.
    if all_ok:
        print("\n  Re-applying app DB grants (restore resets ownership/privileges) ...")
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from grant_db_access import ensure_access, verify_access, _secret
            ensure_access(_secret("db-postgres-password", "DB_ADMIN_PASSWORD"))
            verify_access(_secret("db-password", "DB_PASSWORD"))
        except Exception as e:
            print(f"  WARNING: could not re-apply grants automatically: {e}")
            print("  Run manually: python scripts/grant_db_access.py")

    print(f"\n{'='*60}")
    print(f"  Restore {'COMPLETE' if all_ok else 'PARTIAL — check errors above'}")
    print(f"{'='*60}\n")
    sys.exit(0 if all_ok else 1)

if __name__ == "__main__":
    main()
