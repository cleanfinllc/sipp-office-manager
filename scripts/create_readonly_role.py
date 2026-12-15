#!/usr/bin/env python3
"""Create a read-only DB role (sipp_readonly) for the MCP DB server.

Creates the role with LOGIN and a password, grants SELECT on all tables
in the 4 agent databases, and sets a statement timeout.

Connects as the PostgreSQL admin (postgres), NOT the app user — the app
user lacks privileges to create roles or grant on admin-owned tables.

Requires Cloud SQL proxy running locally:
    python scripts/cloud-sql-proxy.py start

Usage:
    python scripts/create_readonly_role.py          # create role + grants
    python scripts/create_readonly_role.py --verify  # verify role exists + grants
"""

from __future__ import annotations

import os
import sys
import argparse
import subprocess
import structlog

import psycopg2

# Add project root to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.config_loader import tenant_project_id  # noqa: E402

logger = structlog.get_logger(__name__)

ROLE_NAME = "sipp_readonly"
STATEMENT_TIMEOUT_MS = 30_000  # 30 seconds
CONNECTION_LIMIT = 10

PROJECT_ID = os.environ.get("PROJECT_ID") or tenant_project_id()
DB_HOST    = os.environ.get("DB_HOST", "127.0.0.1")
DB_PORT    = os.environ.get("DB_PORT", "")
ADMIN_USER = os.environ.get("DB_ADMIN_USER", "postgres")

# Databases to grant SELECT on (same as grant_db_access.py)
DATABASES = ["ar_db", "ap_db", "om_db", "office_manager_db", "finance_db"]

# ── Secret resolution (mirrors grant_db_access.py) ─────────────────────────────

def _secret(name: str, env_var: str) -> str:
    """Return a password from env var, else Secret Manager (GCP only)."""
    val = os.environ.get(env_var, "")
    if val.strip():
        return val.rstrip("\n")
    platform = os.environ.get("CLOUD_PLATFORM", "")
    if (platform and platform != "gcp") or not PROJECT_ID \
            or PROJECT_ID.startswith("CHANGE_ME") or PROJECT_ID == "your-gcp-project-id":
        # Not a GCP deployment (Azure: passwords arrive as Key Vault reference
        # env vars). Shelling out to gcloud here would die inside a confusing
        # gcloud invocation. Same gate as grant_db_access.py.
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
    # (Azure Flexible Server FQDN needs sslmode=require; the old hardcoded
    # "disable" made this script unusable from the Azure bootstrap job).
    sslmode = os.environ.get("DB_SSLMODE", "")
    if not sslmode:
        no_ssl = DB_HOST.startswith("/") or DB_HOST in ("127.0.0.1", "localhost") or "." not in DB_HOST
        sslmode = "disable" if no_ssl else "require"
    return psycopg2.connect(host=DB_HOST, port=DB_PORT, user=user,
                            password=password, dbname=dbname,
                            connect_timeout=10, sslmode=sslmode)

# ── Create role + grants ───────────────────────────────────────────────────────

def create_role(admin_password: str, readonly_password: str) -> None:
    """Create/ensure the sipp_readonly role and grant SELECT on all tables.

    Connects as the PostgreSQL admin (postgres) to ensure sufficient
    privileges for CREATE ROLE and GRANT on admin-owned tables.
    """
    # Create/alter role in the first database (roles are cluster-wide)
    conn = _connect(ADMIN_USER, admin_password, DATABASES[0])
    conn.autocommit = True
    cur = conn.cursor()
    try:
        # Idempotent: create with LOGIN + password, or alter if exists
        cur.execute(f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT FROM pg_catalog.pg_roles
                    WHERE rolname = %s
                ) THEN
                    CREATE ROLE {ROLE_NAME}
                        WITH LOGIN NOCREATEDB NOCREATEROLE
                        CONNECTION LIMIT {CONNECTION_LIMIT}
                        PASSWORD %s;
                    RAISE NOTICE 'Created role {ROLE_NAME}';
                ELSE
                    ALTER ROLE {ROLE_NAME} LOGIN NOCREATEDB NOCREATEROLE
                        CONNECTION LIMIT {CONNECTION_LIMIT};
                    ALTER ROLE {ROLE_NAME} PASSWORD %s;
                    RAISE NOTICE 'Role {ROLE_NAME} already exists — updated login/password';
                END IF;
            END;
            $$;
        """, (ROLE_NAME, readonly_password, readonly_password))
        logger.info("Role '%s' ensured (LOGIN, conn_limit=%d)", ROLE_NAME, CONNECTION_LIMIT)
    finally:
        cur.close()
        conn.close()

    # Set statement timeout (cluster-wide, applied via ALTER ROLE)
    conn = _connect(ADMIN_USER, admin_password, DATABASES[0])
    conn.autocommit = True
    cur = conn.cursor()
    try:
        cur.execute(f"ALTER ROLE {ROLE_NAME} SET statement_timeout = '{STATEMENT_TIMEOUT_MS}ms'")
        logger.info("Statement timeout set to %ds", STATEMENT_TIMEOUT_MS // 1000)
    finally:
        cur.close()
        conn.close()

    app_user = os.environ.get("DB_USER", "sipp_app")
    app_password = _secret("db-password", "DB_PASSWORD")

    # Grant SELECT on all tables in each database.
    # Cloud SQL's `postgres` is not a true superuser — it cannot grant on tables
    # owned by sipp_app. Pattern mirrors grant_db_access.py: grant per-table from
    # postgres for postgres-owned tables, then reconnect as sipp_app to grant on
    # sipp_app-owned tables, then set ALTER DEFAULT PRIVILEGES for both roles.
    for db in DATABASES:
        # Pass 1 — postgres admin grants on postgres-owned tables
        conn = _connect(ADMIN_USER, admin_password, db)
        conn.autocommit = True
        cur = conn.cursor()
        try:
            cur.execute("SELECT tablename FROM pg_tables "
                        "WHERE schemaname='public' AND tableowner = %s", (ADMIN_USER,))
            admin_tables = [r[0] for r in cur.fetchall()]
            granted, skipped = 0, []
            for t in admin_tables:
                try:
                    cur.execute(f'GRANT SELECT ON public."{t}" TO {ROLE_NAME}')
                    granted += 1
                except psycopg2.Error as e:
                    skipped.append(f"{t}: {str(e).strip().splitlines()[-1]}")
            cur.execute(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{ADMIN_USER}" IN SCHEMA public '
                f'GRANT SELECT ON TABLES TO {ROLE_NAME}'
            )
            logger.info("  %s: postgres-owned tables: granted=%d skipped=%d", db, granted, len(skipped))
            if skipped:
                logger.warning("  %s: skipped: %s", db, skipped)
        finally:
            cur.close()
            conn.close()

        # Pass 2 — sipp_app grants on its own tables (postgres can't grant these)
        try:
            conn2 = _connect(app_user, app_password, db)
            conn2.autocommit = True
            cur2 = conn2.cursor()
            try:
                cur2.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {ROLE_NAME}")
                cur2.execute(
                    f'ALTER DEFAULT PRIVILEGES FOR ROLE "{app_user}" IN SCHEMA public '
                    f'GRANT SELECT ON TABLES TO {ROLE_NAME}'
                )
                logger.info("  %s: GRANT SELECT on all tables → %s", db, ROLE_NAME)
            finally:
                cur2.close()
                conn2.close()
        except psycopg2.Error as e:
            logger.warning("  %s: sipp_app grant pass skipped: %s", db, e)

    logger.info("Done. Role '%s' has SELECT on all tables, %ds statement timeout.",
                ROLE_NAME, STATEMENT_TIMEOUT_MS // 1000)

# ── Verify ────────────────────────────────────────────────────────────────────

def verify_role(admin_password: str) -> bool:
    """Verify the role exists with LOGIN and has SELECT grants per database."""
    ok = True

    # Check role exists with LOGIN
    conn = _connect(ADMIN_USER, admin_password, DATABASES[0])
    conn.autocommit = True
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT rolname, rolcanlogin, rolconnlimit
              FROM pg_catalog.pg_roles
             WHERE rolname = %s
        """, (ROLE_NAME,))
        row = cur.fetchone()
        if not row:
            logger.error("Role '%s' does NOT exist", ROLE_NAME)
            return False
        can_login = row[1]
        conn_limit = row[2]
        if not can_login:
            logger.error("Role '%s' exists but NOLOGIN — cannot connect!", ROLE_NAME)
            ok = False
        else:
            logger.info("Role '%s' exists (LOGIN=%s, conn_limit=%s)", row[0], can_login, conn_limit)
    finally:
        cur.close()
        conn.close()

    # Check table grants in each database
    for db in DATABASES:
        try:
            conn = _connect(ADMIN_USER, admin_password, db)
        except Exception as e:
            logger.warning("  %s: could not connect: %s", db, e)
            ok = False
            continue
        conn.autocommit = True
        cur = conn.cursor()
        try:
            # Use pg_catalog to check grants — information_schema.role_table_grants
            # only shows grants visible to the connected user (postgres), which misses
            # grants made by sipp_app on its own tables.
            cur.execute("""
                SELECT count(*)
                  FROM pg_class c
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE c.relkind = 'r'
                   AND n.nspname = 'public'
                   AND has_table_privilege(%s, c.oid, 'SELECT')
            """, (ROLE_NAME,))
            count = cur.fetchone()[0]
            if count == 0:
                logger.error("  %s: 0 tables with SELECT grant — role cannot read!", db)
                ok = False
            else:
                logger.info("  %s: %d tables with SELECT grant", db, count)
        finally:
            cur.close()
            conn.close()

    if ok:
        logger.info("Verification PASSED — %s is ready for read-only queries", ROLE_NAME)
    else:
        logger.error("Verification FAILED — see errors above")
    return ok

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Create/verify sipp_readonly DB role")
    parser.add_argument("--verify", action="store_true",
                        help="Verify role exists and has grants (no changes)")
    args = parser.parse_args()
    # No default port: 127.0.0.1:5432 may be the production proxy, the DR
    # copy or nothing at all. Name it (db.connection.require_db_port).
    from db.connection import require_db_port
    try:
        require_db_port()
    except RuntimeError as exc:
        sys.exit(f"ERROR: {exc}")

    admin_password = _secret("db-postgres-password", "DB_ADMIN_PASSWORD")

    if args.verify:
        ok = verify_role(admin_password)
        sys.exit(0 if ok else 1)
    else:
        readonly_password = _secret("db-readonly-password", "DB_READONLY_PASSWORD")
        create_role(admin_password, readonly_password)
        # Auto-verify after creation
        ok = verify_role(admin_password)
        sys.exit(0 if ok else 1)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()