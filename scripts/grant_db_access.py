#!/usr/bin/env python3
"""
grant_db_access.py — Ensure the application DB user (sipp_app) has full access to
every table in all four Cloud SQL databases, then verify it.

WHY THIS EXISTS
    The schema is applied as the `postgres` admin, so most tables are owned by
    `postgres` while the app connects as `sipp_app`. Without explicit grants the
    dashboard authenticates but every read of a postgres-owned table fails with
    `permission denied`. A backup/restore (see scripts/db-restore.py, which
    DROP+CREATEs each database) resets ownership/privileges and re-introduces the
    gap. This script makes access idempotent and restore-safe.

HOW
    Connects as an admin role (postgres) to grant, then as the app role to verify.
        admin password : $DB_ADMIN_PASSWORD  or Secret Manager `db-postgres-password`
        app   password : $DB_PASSWORD        or Secret Manager `db-password`
    Both go through the Cloud SQL proxy (127.0.0.1, its own port —
    db.connection.cloud_sql_proxy_port(); the caller sets DB_PORT).

USAGE
    python scripts/grant_db_access.py                # grant + verify
    python scripts/grant_db_access.py --verify-only  # check access, no changes
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import psycopg2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.config_loader import tenant_project_id  # noqa: E402

PROJECT_ID = os.environ.get("PROJECT_ID") or tenant_project_id()
DB_HOST    = os.environ.get("DB_HOST", "127.0.0.1")
DB_PORT    = os.environ.get("DB_PORT", "")
APP_USER   = os.environ.get("DB_USER", "sipp_app")
ADMIN_USER = os.environ.get("DB_ADMIN_USER", "postgres")
DATABASES  = ["ar_db", "ap_db", "om_db", "office_manager_db", "finance_db"]


def _gcloud_fallback_available() -> bool:
    """True when reading a secret via gcloud can plausibly work.

    Never on a non-GCP cloud (CLOUD_PLATFORM says so explicitly), and never
    when the resolved project id is missing or a sanitized placeholder. Gating
    on $PROJECT_ID alone broke the legitimate local-GCP workflow where the
    project comes only from config/tenant.json (tenant_project_id()).
    """
    platform = os.environ.get("CLOUD_PLATFORM", "")
    if platform and platform != "gcp":
        return False
    return bool(PROJECT_ID) and not PROJECT_ID.startswith("CHANGE_ME") \
        and PROJECT_ID != "your-gcp-project-id"

# ── Secret resolution (raw bytes — never strip a password) ──────────────────────

def _secret(name: str, env_var: str) -> str:
    """Return a password from env var, else Secret Manager (GCP only). Strips only a
    trailing newline (passwords may legitimately contain other whitespace)."""
    val = os.environ.get(env_var, "")
    if val.strip():
        return val.rstrip("\n")
    if not _gcloud_fallback_available():
        # Not a GCP deployment (Azure: admin/app passwords arrive as env vars
        # from Key Vault references). Shelling out to gcloud here would die
        # inside a confusing gcloud invocation.
        raise SystemExit(
            f"  ERROR: ${env_var} is not set and no usable GCP project id is "
            f"configured (not a GCP deployment). The secret must be provided "
            f"as an environment variable."
        )
    proc = subprocess.run(
        ["gcloud", "secrets", "versions", "access", "latest",
         "--secret", name, "--project", PROJECT_ID],
        capture_output=True, shell=False,
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"  ERROR: could not read secret '{name}'. Set ${env_var} or check ADC.\n"
            f"  {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc.stdout.decode("utf-8").rstrip("\n")

def _connect(user: str, password: str, dbname: str):
    # sslmode from DB_SSLMODE, else the app's heuristic (db/connection.py):
    # no SSL for sockets/localhost/single-label hosts, require otherwise
    # (Azure Flexible Server FQDN needs sslmode=require).
    sslmode = os.environ.get("DB_SSLMODE", "")
    if not sslmode:
        no_ssl = DB_HOST.startswith("/") or DB_HOST in ("127.0.0.1", "localhost") or "." not in DB_HOST
        sslmode = "disable" if no_ssl else "require"
    return psycopg2.connect(host=DB_HOST, port=DB_PORT, user=user,
                            password=password, dbname=dbname,
                            connect_timeout=10, sslmode=sslmode)

# ── Grant ───────────────────────────────────────────────────────────────────────

def ensure_access(admin_password: str) -> None:
    """Idempotently grant APP_USER access to every non-app-owned object in each DB.

    Grants per-object (not GRANT ON ALL) because Cloud SQL's `postgres` is not a
    true superuser and cannot grant on tables owned by a third role — a single
    GRANT ON ALL would abort the whole batch. Tables already owned by APP_USER are
    skipped (the owner always has full access).
    """
    for db in DATABASES:
        conn = _connect(ADMIN_USER, admin_password, db)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(f'GRANT USAGE, CREATE ON SCHEMA public TO "{APP_USER}"')

        cur.execute("SELECT tablename FROM pg_tables "
                    "WHERE schemaname='public' AND tableowner <> %s", (APP_USER,))
        tables = [r[0] for r in cur.fetchall()]
        granted_t, skipped_t = 0, []
        for t in tables:
            try:
                cur.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON public."{t}" '
                            f'TO "{APP_USER}"')
                granted_t += 1
            except psycopg2.Error as e:
                skipped_t.append(f"{t} ({str(e).strip().splitlines()[-1]})")

        cur.execute("SELECT s.relname FROM pg_class s "
                    "JOIN pg_roles r ON r.oid = s.relowner "
                    "JOIN pg_namespace n ON n.oid = s.relnamespace "
                    "WHERE s.relkind='S' AND n.nspname='public' AND r.rolname <> %s",
                    (APP_USER,))
        seqs = [r[0] for r in cur.fetchall()]
        granted_s = 0
        for sname in seqs:
            try:
                cur.execute(f'GRANT USAGE, SELECT ON SEQUENCE public."{sname}" '
                            f'TO "{APP_USER}"')
                granted_s += 1
            except psycopg2.Error:
                pass

        # Future objects created by the admin role (the typical restore/schema
        # creator) auto-grant to APP_USER. Not needed for APP_USER itself — it
        # owns anything it creates — and setting it for APP_USER would require
        # `postgres` to be a member of that role.
        cur.execute(f'ALTER DEFAULT PRIVILEGES FOR ROLE "{ADMIN_USER}" IN SCHEMA public '
                    f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{APP_USER}"')
        cur.execute(f'ALTER DEFAULT PRIVILEGES FOR ROLE "{ADMIN_USER}" IN SCHEMA public '
                    f'GRANT USAGE, SELECT ON SEQUENCES TO "{APP_USER}"')
        conn.close()
        print(f"  {db}: granted {granted_t} tables, {granted_s} sequences"
              + (f"  (skipped {len(skipped_t)}: {skipped_t})" if skipped_t else ""))

# ── Verify ────────────────────────────────────────────────────────────────────

def verify_access(app_password: str) -> bool:
    """Return True if APP_USER can SELECT every public table in every DB."""
    ok = True
    for db in DATABASES:
        conn = _connect(APP_USER, app_password, db)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
        tables = [r[0] for r in cur.fetchall()]
        denied = []
        for t in tables:
            cur.execute("SELECT has_table_privilege(%s, %s, 'SELECT')",
                        (APP_USER, f'public."{t}"'))
            if not cur.fetchone()[0]:
                denied.append(t)
        conn.close()
        if denied:
            ok = False
            print(f"  FAIL {db}: {APP_USER} cannot SELECT {len(denied)} table(s): {denied}")
        else:
            print(f"  OK   {db}: {APP_USER} can read all {len(tables)} tables")
    return ok

def main() -> int:
    ap = argparse.ArgumentParser(description="Ensure + verify sipp_app DB access")
    ap.add_argument("--verify-only", action="store_true",
                    help="Only check access; make no changes")
    args = ap.parse_args()
    # No default port: 127.0.0.1:5432 may be the production proxy, the DR
    # copy or nothing at all. Name it (db.connection.require_db_port).
    from db.connection import require_db_port
    try:
        require_db_port()
    except RuntimeError as exc:
        sys.exit(f"ERROR: {exc}")

    if not args.verify_only:
        print("== Granting DB access ==")
        ensure_access(_secret("db-postgres-password", "DB_ADMIN_PASSWORD"))

    print("== Verifying DB access ==")
    if verify_access(_secret("db-password", "DB_PASSWORD")):
        print("  All databases readable by", APP_USER)
        return 0
    print("  Access check FAILED — run without --verify-only to repair.", file=sys.stderr)
    return 1

if __name__ == "__main__":
    raise SystemExit(main())
