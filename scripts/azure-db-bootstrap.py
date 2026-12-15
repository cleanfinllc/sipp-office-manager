#!/usr/bin/env python3
"""One-shot DB bootstrap for Azure Flexible Server.

Started manually with `az containerapp job start --name sipp-db-bootstrap`.
Runs INSIDE the Azure network so no workstation/CI IP needs allowlisting.

  1. `CREATE EXTENSION vector` in every database — office_manager_db declares
     rag_documents.embedding vector(768), and the extension must exist before
     the migration chain runs (the baseline's CREATE TABLE would fail with
     `type "vector" does not exist`). On Flexible Server the extension is only
     *available* because the azure.extensions server parameter was enabled
     (owner decision 2026-08-12; requires a server restart).
  2. Create/refresh the sipp_app LOGIN role as the admin role (Flexible Server
     has no superuser; sipp_app is an ordinary login, never the admin).
  3. `db_migrate.py upgrade head` as the DDL role — the full Alembic chain,
     which since PR #114 bootstraps an empty cluster.
  4. `grant_db_access.py` — grants + verifies sipp_app access to every table.
  5. `create_readonly_role.py` — mint/refresh sipp_readonly. On GCP this runs
     from deploy.py's action_grants; on Azure the bootstrap job is the only
     thing inside the network, so it owns this step too. Without it the
     dashboard ships DB_READONLY_* credentials for a login that does not exist.
  6. `verify_migration_state.py` — the remote schema must match the canonical
     db/schema/*.sql split files (both directions). A bootstrap that migrated
     but drifted exits non-zero instead of reporting success.

Password model matches GCP: db-postgres-password = the ADMIN role password
(sipp_admin, the Pulumi administrator_login), db-password = the APPLICATION
role password (sipp_app).
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ALL_DBS = ["om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"]


def _connect(user: str, password: str, dbname: str):
    import psycopg2
    return psycopg2.connect(
        host=os.environ["DB_HOST"], port=os.environ.get("DB_PORT", "5432"),
        user=user, password=password, dbname=dbname,
        connect_timeout=10, sslmode=os.environ.get("DB_SSLMODE", "require"),
    )


def _ensure_vector_extension() -> None:
    admin_user = os.environ.get("DB_DDL_USER", "sipp_admin")
    admin_password = os.environ["DB_ADMIN_PASSWORD"]
    for db in ALL_DBS:
        conn = _connect(admin_user, admin_password, db)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            print(f"  vector extension OK in {db}")
        finally:
            conn.close()


def _ensure_app_role() -> None:
    admin_user = os.environ.get("DB_DDL_USER", "sipp_admin")
    admin_password = os.environ["DB_ADMIN_PASSWORD"]
    app_user = os.environ.get("DB_USER", "sipp_app")
    app_password = os.environ["DB_PASSWORD"]
    conn = _connect(admin_user, admin_password, "postgres")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app_user,))
        if cur.fetchone() is None:
            cur.execute(f'CREATE ROLE "{app_user}" LOGIN PASSWORD %s', (app_password,))
            print(f"  created role {app_user}")
        else:
            cur.execute(f'ALTER ROLE "{app_user}" LOGIN PASSWORD %s', (app_password,))
            print(f"  refreshed role {app_user}")
    conn.close()


def main() -> int:
    # 1. vector extension (before the rag migration runs)
    _ensure_vector_extension()

    # 2. application login role (ordinary role, never the admin)
    _ensure_app_role()

    # 3. migration chain as the DDL role — override DB_USER/DB_PASSWORD so the
    #    migrate connects as sipp_admin with the ADMIN password.
    admin_env = dict(os.environ)
    admin_env["DB_USER"] = os.environ.get("DB_DDL_USER", "sipp_admin")
    admin_env["DB_PASSWORD"] = os.environ["DB_ADMIN_PASSWORD"]
    r = subprocess.run(
        [sys.executable, "scripts/db_migrate.py", "upgrade", "head"],
        env=admin_env,
    )
    if r.returncode != 0:
        print("  db_migrate upgrade head FAILED", file=sys.stderr)
        return r.returncode

    # 4. grants + verify — grant connects as DB_ADMIN_USER/DB_ADMIN_PASSWORD,
    #    verify as DB_USER/DB_PASSWORD (the job env already carries both).
    r = subprocess.run(
        [sys.executable, "scripts/grant_db_access.py"],
        env=dict(os.environ),
    )
    if r.returncode != 0:
        print("  grant_db_access FAILED", file=sys.stderr)
        return r.returncode

    # 5. read-only role for the MCP DB server — admin/readonly passwords come
    #    from the job env (DB_ADMIN_PASSWORD / DB_READONLY_PASSWORD).
    r = subprocess.run(
        [sys.executable, "scripts/create_readonly_role.py"],
        env=dict(os.environ),
    )
    if r.returncode != 0:
        print("  create_readonly_role FAILED", file=sys.stderr)
        return r.returncode

    # 6. schema parity — the migrated remote databases must match the
    #    canonical db/schema/*.sql exactly (missing AND extra tables/columns).
    #    Run as the DDL role: information_schema only shows what the connected
    #    role can see, and sipp_app's view would under-report.
    r = subprocess.run(
        [sys.executable, "scripts/verify_migration_state.py"],
        env=admin_env,
    )
    if r.returncode != 0:
        print("  verify_migration_state FAILED — remote schema drifts from "
              "db/schema/*.sql", file=sys.stderr)
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(main())
