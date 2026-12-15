#!/usr/bin/env python3
"""One-shot DB bootstrap for RDS PostgreSQL.

Launched as a one-off ECS task by deploy.py (`aws ecs run-task`, PR 5) and
polled to a terminal state. Runs INSIDE the VPC so no workstation/CI IP needs
allowlisting (RDS is not publicly reachable).

  1. `CREATE DATABASE` for the four non-primary databases — the AWS Pulumi
     provider has no RDS Database resource, so ar_db/ap_db/office_manager_db/
     finance_db are created here (om_db is created by RDS at provision).
  2. `CREATE EXTENSION vector` in every database — RDS PostgreSQL 15.2+ ships
     pgvector available out of the box (no parameter-group change or restart
     like Azure Flexible Server); office_manager_db declares
     rag_documents.embedding vector(768).
  3. Create/refresh the sipp_app LOGIN role as the admin role (sipp_admin is
     rds_superuser; sipp_app is an ordinary login, never the admin).
  4. `db_migrate.py upgrade head` as the DDL role — the full Alembic chain,
     which since PR #114 bootstraps an empty cluster.
  5. `grant_db_access.py` — grants + verifies sipp_app access to every table.
  6. `create_readonly_role.py` — mint/refresh sipp_readonly. On GCP this runs
     from deploy.py's action_grants; on AWS the bootstrap task is the only
     thing inside the VPC, so it owns this step too. Without it the dashboard
     ships DB_READONLY_* credentials for a login that does not exist.
  7. `verify_migration_state.py` — the remote schema must match the canonical
     db/schema/*.sql split files (both directions).

Password model matches GCP/Azure: db-postgres-password = the ADMIN role
password (sipp_admin, the RDS master user), db-password = the APPLICATION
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


def _ensure_databases() -> None:
    """Create the four non-primary databases (om_db already exists from RDS)."""
    admin_user = os.environ.get("DB_DDL_USER", "sipp_admin")
    admin_password = os.environ["DB_ADMIN_PASSWORD"]
    conn = _connect(admin_user, admin_password, "postgres")
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT datname FROM pg_database")
            existing = {row[0] for row in cur.fetchall()}
            for db in ALL_DBS:
                if db in existing:
                    print(f"  database {db} already exists")
                    continue
                cur.execute(f'CREATE DATABASE "{db}"')
                print(f"  created database {db}")
    finally:
        conn.close()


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
    # 1. databases (AWS provider cannot declare them)
    _ensure_databases()

    # 2. vector extension (before the rag migration runs)
    _ensure_vector_extension()

    # 3. application login role (ordinary role, never the admin)
    _ensure_app_role()

    # 4. migration chain as the DDL role — override DB_USER/DB_PASSWORD so the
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

    # 5. grants + verify — grant connects as DB_ADMIN_USER/DB_ADMIN_PASSWORD,
    #    verify as DB_USER/DB_PASSWORD (the task env already carries both).
    r = subprocess.run(
        [sys.executable, "scripts/grant_db_access.py"],
        env=dict(os.environ),
    )
    if r.returncode != 0:
        print("  grant_db_access FAILED", file=sys.stderr)
        return r.returncode

    # 6. read-only role for the MCP DB server — admin/readonly passwords come
    #    from the task env (DB_ADMIN_PASSWORD / DB_READONLY_PASSWORD).
    r = subprocess.run(
        [sys.executable, "scripts/create_readonly_role.py"],
        env=dict(os.environ),
    )
    if r.returncode != 0:
        print("  create_readonly_role FAILED", file=sys.stderr)
        return r.returncode

    # 7. schema parity — the migrated remote databases must match the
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
