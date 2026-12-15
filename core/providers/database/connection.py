"""ConnectionProvider — wraps db/connection.py factory into the DatabaseProvider interface."""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# Make project root importable when this module is loaded from a subdirectory.
_PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from db.connection import get_connection  # noqa: E402
from .base import DatabaseProvider

class ConnectionProvider(DatabaseProvider):
    """Database provider that delegates to db/connection.py.

    Always uses PostgreSQL via Cloud SQL Auth Proxy (or direct TCP).
    Requires DB_HOST to be set and Cloud SQL proxy running for local dev.
    """

    def __init__(self, **_kwargs) -> None:
        pass

    # ── DatabaseProvider interface ────────────────────────────────────────────

    @contextmanager
    def connect(self, module_name: str):
        conn = get_connection(module_name)
        try:
            yield conn
        finally:
            conn.close()

    def execute(
        self,
        module_name: str,
        sql: str,
        params: tuple | dict | None = None,
    ) -> Any:
        conn = get_connection(module_name)
        try:
            cur = conn.execute(sql, params)
            if sql.strip().upper().startswith("SELECT"):
                return cur.fetchall()
            return cur.rowcount
        finally:
            conn.close()

    def execute_many(
        self,
        module_name: str,
        sql: str,
        params_list: list[tuple] | list[dict],
    ) -> int:
        conn = get_connection(module_name)
        try:
            cur = conn.executemany(sql, params_list)
            return cur.rowcount
        finally:
            conn.close()

    def get_analytics_conn(self):
        """Return a DuckDB connection with all four PostgreSQL databases attached via postgres_scanner."""
        try:
            import duckdb
        except ImportError as exc:
            raise ImportError("duckdb not installed: pip install duckdb") from exc

        from db.connection import require_db_port
        host     = os.environ.get("DB_HOST", "127.0.0.1")
        port     = (os.environ.get("DB_PORT", "5432") if host.startswith("/")
                    else require_db_port())
        user     = os.environ.get("DB_USER", "postgres")
        password = os.environ.get("DB_PASSWORD", "")

        duck = duckdb.connect()
        duck.execute("INSTALL postgres; LOAD postgres;")

        for schema, db_name in [("ar", "ar_db"), ("ap", "ap_db"),
                                 ("om", "om_db"), ("office_manager", "office_manager_db")]:
            dsn = (f"host={host} port={port} user={user} "
                   f"password={password} dbname={db_name}")
            duck.execute(f"ATTACH '{dsn}' AS {schema} (TYPE POSTGRES, READ_ONLY)")

        return duck