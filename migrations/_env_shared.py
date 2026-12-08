"""Shared Alembic environment helper for all 4 SIPP databases.

Each DB's env.py calls run_migrations(db_name) from here. We use raw SQL
mode (op.execute()) throughout — no SQLAlchemy ORM autogenerate.

Connection: psycopg2 via a libpq keyword DSN, identical to how the app
connects in db/connection.py::_get_postgres_dsn. This works in every context:
  - local CLI:  DB_HOST=127.0.0.1  (Cloud SQL Auth Proxy, TCP)
  - Cloud Run:  DB_HOST=/cloudsql/<conn-name>  (Cloud SQL unix socket)
A SQLAlchemy URL cannot represent a unix-socket host in the netloc, so we
build the keyword DSN and hand it to SQLAlchemy through a psycopg2 creator.

Credentials: DB_USER/DB_PASSWORD env vars or Secret Manager `db-password`.
"""
from __future__ import annotations

import os
import subprocess

from alembic import context
from sqlalchemy import create_engine, pool

PROJECT_ID = os.environ.get("PROJECT_ID", "your-gcp-project-id")


def _get_password() -> str:
    # The DSN connects as DB_DDL_USER when it is set (see _build_dsn), so the
    # password must be that ROLE's password. On Azure DB_PASSWORD is the APP
    # password (KV `db-password`) while the DDL role is sipp_admin — pairing
    # DB_DDL_USER with DB_PASSWORD is exactly the auth failure every dashboard
    # cold-start migrate hit (W10 live finding 2). A dedicated DB_DDL_PASSWORD
    # therefore wins whenever the DDL user is in play.
    if os.environ.get("DB_DDL_USER"):
        ddl_val = os.environ.get("DB_DDL_PASSWORD", "")
        if ddl_val.strip():
            return ddl_val.rstrip("\n")
    val = os.environ.get("DB_PASSWORD", "")
    if val.strip():
        return val.rstrip("\n")
    if not os.environ.get("PROJECT_ID"):
        # Not a GCP deployment (Azure: DB_PASSWORD arrives as a Key Vault
        # reference env var). The gcloud fallback would run against the
        # "your-gcp-project-id" placeholder and fail confusingly.
        raise SystemExit(
            "Cannot read db-password: DB_PASSWORD is not set and PROJECT_ID is "
            "not set (non-GCP deployment). On Azure DB_PASSWORD arrives as a "
            "Key Vault reference environment variable."
        )
    proc = subprocess.run(
        ["gcloud", "secrets", "versions", "access", "latest",
         "--secret", "db-password", "--project", PROJECT_ID],
        capture_output=True, shell=False,
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"Cannot read db-password secret: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc.stdout.decode("utf-8").rstrip("\n")


def _build_dsn(db_name: str) -> str:
    """Build a libpq keyword DSN — mirrors db/connection.py::_get_postgres_dsn.

    Handles both a unix-socket host (DB_HOST=/cloudsql/...) and a TCP host
    (DB_HOST=127.0.0.1). SSL is disabled for sockets/localhost/single-label
    hosts and required for a Cloud SQL IP/FQDN, matching the app exactly.
    """
    host = os.environ.get("DB_HOST", "127.0.0.1")
    port = os.environ.get("DB_PORT", "5432")
    # Alembic is a DDL path: it runs CREATE/ALTER/DROP. sipp_app does not own
    # these tables; connecting as a non-owner fails (and, per this repo's
    # history, silently rolls back). Always use the DDL role explicitly.
    user = os.environ.get("DB_DDL_USER") or os.environ.get("DB_USER", "postgres")
    password = _get_password()

    sslmode = os.environ.get("DB_SSLMODE", "")
    if not sslmode:
        no_ssl = host.startswith("/") or host in ("127.0.0.1", "localhost") or "." not in host
        sslmode = "disable" if no_ssl else "require"
    return (
        f"host={host} port={port} user={user} password={password} "
        f"dbname={db_name} sslmode={sslmode}"
    )


def run_migrations(db_name: str) -> None:
    """Run pending Alembic migrations for `db_name`.

    Connects via a psycopg2 creator using the libpq keyword DSN so unix-socket
    (Cloud Run) and TCP (local proxy) connections both work without URL-encoding
    pitfalls.
    """
    import psycopg2

    dsn = _build_dsn(db_name)
    connectable = create_engine(
        "postgresql+psycopg2://",
        creator=lambda: psycopg2.connect(dsn),
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=None,
            compare_type=False,
        )
        with context.begin_transaction():
            context.run_migrations()
