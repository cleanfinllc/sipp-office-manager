#!/usr/bin/env python3
"""
db-backup.py — Backup all 4 Cloud SQL PostgreSQL databases to local disk.

Dumps each database via pg_dump through the Cloud SQL Auth Proxy
(127.0.0.1 on db.connection.cloud_sql_proxy_port(); DB_PORT is required). Creates a timestamped directory with compressed SQL
dumps and a manifest JSON. Optionally uploads the entire backup to GCS.

Prerequisites:
    - Cloud SQL proxy running:  python scripts/cloud-sql-proxy.py start
    - pg_dump installed:        comes with PostgreSQL client tools
      Windows: https://www.postgresql.org/download/windows/
      Mac:     brew install postgresql
      Ubuntu:  sudo apt install postgresql-client

Usage:
    python scripts/db-backup.py
    python scripts/db-backup.py --output /path/to/backups
    python scripts/db-backup.py --db om_db ar_db          # specific databases
    python scripts/db-backup.py --upload                  # also upload to GCS
    python scripts/db-backup.py --no-compress             # plain SQL, no gzip

Restore:
    python scripts/db-restore.py --backup backups/2026-06-02_143000
"""

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config_loader import tenant_project_id  # noqa: E402

DATABASES = ["om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"]

# Connection defaults — match db/connection.py env var names
DB_HOST     = os.environ.get("DB_HOST", "127.0.0.1")
DB_PORT     = os.environ.get("DB_PORT", "")
DB_USER     = os.environ.get("DB_USER", "sipp_app")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "")

def _resolve_password() -> str:
    """Resolve DB password: env var → Secret Manager → prompt."""
    if DB_PASSWORD:
        return DB_PASSWORD
    try:
        from google.cloud import secretmanager
        project_id = os.environ.get("PROJECT_ID") or tenant_project_id()
        client = secretmanager.SecretManagerServiceClient()
        name   = f"projects/{project_id}/secrets/db-password/versions/latest"
        resp   = client.access_secret_version(request={"name": name})
        pwd    = resp.payload.data.decode("utf-8").strip()
        print("  [GCP] DB password loaded from Secret Manager")
        return pwd
    except Exception as e:
        print(f"  WARN: Could not load from Secret Manager: {e}")

    import getpass
    return getpass.getpass("  DB password: ")

def _pg_dump(db_name: str, dest_file: Path, password: str, compress: bool) -> dict:
    """Run pg_dump for one database. Returns {ok, size_bytes, duration_s, error}."""
    pg_dump = shutil.which("pg_dump")
    if not pg_dump:
        return {"ok": False, "error": "pg_dump not found in PATH — install PostgreSQL client tools"}

    env = os.environ.copy()
    env["PGPASSWORD"] = password

    cmd = [
        pg_dump,
        f"--host={DB_HOST}",
        f"--port={DB_PORT}",
        f"--username={DB_USER}",
        "--format=plain",        # plain SQL — human readable, works with psql restore
        "--no-password",
        "--encoding=UTF8",
        "--verbose",
        db_name,
    ]

    t0  = time.perf_counter()
    sql_file = dest_file.with_suffix(".sql")

    result = subprocess.run(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    if result.returncode != 0:
        err = result.stderr.decode(errors="replace").strip()[-500:]
        return {"ok": False, "error": err, "duration_s": time.perf_counter() - t0}

    sql_bytes = result.stdout

    if compress:
        with gzip.open(dest_file, "wb", compresslevel=6) as f:
            f.write(sql_bytes)
    else:
        sql_file.write_bytes(sql_bytes)
        dest_file = sql_file

    duration = time.perf_counter() - t0
    size     = dest_file.stat().st_size
    return {"ok": True, "size_bytes": size, "duration_s": round(duration, 1)}

def _row_counts(db_name: str, password: str) -> dict:
    """Return {table: row_count} for all tables — EXACT counts, not estimates.

    This used to read ``pg_stat_user_tables.n_live_tup``, which is a statistics
    estimate maintained by the stats collector and reads **0 until ANALYZE or
    autovacuum has touched the table**. The result: every manifest recorded
    zero rows for almost everything. Measured 2026-08-12 — `om_db` reported 0
    across all 64 tables while `incident_tracker` held 239 rows, and only
    `office_manager_db` (constantly written, so autovacuum had run) showed any
    non-zero values at all.

    The dumps themselves were fine. What was broken is the only artifact a
    human would check to tell a good backup from an empty one: a backup that
    silently dumped nothing would have produced an identical-looking manifest.
    Same family as a cleanup fixture that never commits — the check reports,
    but it is not measuring the thing it names.

    Exact counts cost a sequential scan per table. At this corpus (~70 MB
    across five databases) that is well under a second in total, which is a
    trivial price for an integrity record that means something.
    """
    try:
        import psycopg2
        from psycopg2 import sql
        conn = psycopg2.connect(
            host=DB_HOST, port=DB_PORT, user=DB_USER,
            password=password, dbname=db_name,
        )
        cur = conn.cursor()
        cur.execute("""
            SELECT schemaname, relname
            FROM pg_stat_user_tables
            ORDER BY schemaname, relname
        """)
        tables = cur.fetchall()
        counts: dict[str, int | str] = {}
        for schema, table in tables:
            try:
                cur.execute(sql.SQL("SELECT count(*) FROM {}.{}").format(
                    sql.Identifier(schema), sql.Identifier(table)))
                counts[f"{schema}.{table}"] = cur.fetchone()[0]
            except Exception as exc:
                # Never let one unreadable table cost the whole manifest, but
                # record WHY rather than writing a 0 that reads as "empty".
                conn.rollback()
                counts[f"{schema}.{table}"] = f"error: {type(exc).__name__}"
        conn.close()
        return counts
    except Exception as e:
        return {"error": str(e)}

def _upload_to_gcs(backup_dir: Path, project_id: str) -> bool:
    """Upload backup directory to GCS bucket."""
    try:
        from google.cloud import storage as gcs
        client     = gcs.Client(project=project_id)
        bucket_name = f"sipp-{project_id}-data"
        bucket     = client.bucket(bucket_name)
        ts         = backup_dir.name
        uploaded   = 0
        for f in backup_dir.iterdir():
            blob = bucket.blob(f"db-backups/{ts}/{f.name}")
            blob.upload_from_filename(str(f))
            uploaded += 1
        print(f"  [GCS] Uploaded {uploaded} files → gs://{bucket_name}/db-backups/{ts}/")
        return True
    except Exception as e:
        print(f"  WARN: GCS upload failed: {e}")
        return False

def main():
    parser = argparse.ArgumentParser(description="Backup Cloud SQL databases to local disk")
    parser.add_argument("--output",      default=str(ROOT / "backups"),
                        help="Parent directory for backups (default: ./backups)")
    parser.add_argument("--db",          nargs="+", default=DATABASES,
                        help="Databases to backup (default: all 4)")
    parser.add_argument("--upload",      action="store_true",
                        help="Also upload backup to GCS after completing")
    parser.add_argument("--no-compress", dest="compress", action="store_false", default=True,
                        help="Save plain SQL files instead of .sql.gz")
    parser.add_argument("--project",     default=os.environ.get("PROJECT_ID") or tenant_project_id(),
                        help="GCP project ID (for Secret Manager + GCS upload)")
    args = parser.parse_args()
    # No default port: 127.0.0.1:5432 may be the production proxy, the DR
    # copy or nothing at all. Name it (db.connection.require_db_port).
    from db.connection import require_db_port
    try:
        require_db_port()
    except RuntimeError as exc:
        sys.exit(f"ERROR: {exc}")

    # ── Resolve password ──────────────────────────────────────────────────────
    password = _resolve_password()
    if not password:
        print("ERROR: DB password is required.", file=sys.stderr)
        sys.exit(1)

    # ── Create backup directory ───────────────────────────────────────────────
    ts         = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    backup_dir = Path(args.output) / ts
    backup_dir.mkdir(parents=True, exist_ok=True)
    ext        = ".sql.gz" if args.compress else ".sql"

    print(f"\n{'='*60}")
    print(f"  SIPP Database Backup — {ts}")
    print(f"  Output : {backup_dir}")
    print(f"  Format : {'compressed SQL (gzip)' if args.compress else 'plain SQL'}")
    print(f"  Databases: {', '.join(args.db)}")
    print(f"{'='*60}\n")

    # ── Dump each database ────────────────────────────────────────────────────
    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "host":       DB_HOST,
        "port":       DB_PORT,
        "user":       DB_USER,
        "compress":   args.compress,
        "databases":  {},
    }

    all_ok = True
    for db in args.db:
        print(f"  Dumping {db} ...", end="", flush=True)
        dest     = backup_dir / f"{db}{ext}"
        result   = _pg_dump(db, dest, password, args.compress)
        counts   = _row_counts(db, password) if result["ok"] else {}
        manifest["databases"][db] = {**result, "file": dest.name, "row_counts": counts}

        if result["ok"]:
            mb = result["size_bytes"] / 1_048_576
            print(f"  OK  {mb:.1f} MB  ({result['duration_s']}s)")
        else:
            print(f"  FAIL\n    {result.get('error', '')}")
            all_ok = False

    # ── Write manifest ────────────────────────────────────────────────────────
    manifest_path = backup_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"\n  Manifest → {manifest_path}")

    # ── Summary ───────────────────────────────────────────────────────────────
    total_mb = sum(
        r.get("size_bytes", 0) for r in manifest["databases"].values()
    ) / 1_048_576
    print(f"\n{'='*60}")
    print(f"  Backup {'COMPLETE' if all_ok else 'PARTIAL'} — {backup_dir.name}")
    print(f"  Total size : {total_mb:.1f} MB")
    print(f"  Files      : {backup_dir}")
    print(f"{'='*60}\n")

    # ── Optional GCS upload ───────────────────────────────────────────────────
    if args.upload:
        print("  Uploading to GCS ...")
        _upload_to_gcs(backup_dir, args.project)

    # ── Restore hint ─────────────────────────────────────────────────────────
    print("To restore this backup:")
    print(f"  python scripts/db-restore.py --backup {backup_dir}\n")

    sys.exit(0 if all_ok else 1)

if __name__ == "__main__":
    main()
