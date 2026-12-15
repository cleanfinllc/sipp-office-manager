"""A pooled connection the server dropped is replaced — against a REAL Postgres.

The unit fakes mirror psycopg2 as read from its source; this proves it. A
second connection terminates the pooled connection's backend
(``pg_terminate_backend``), which is what Cloud SQL's idle drop looks like
to the client, and the next ``get_connection`` must still answer.

Writes nothing: it ends one backend it opened itself.
"""
from __future__ import annotations

import pytest


def _db_reason() -> str:
    try:
        from db.connection import get_connection
        with get_connection("om") as c:
            c.execute("SELECT 1")
        return ""
    except Exception as exc:  # pragma: no cover - environment gate
        return f"om database unreachable: {exc}"


pytestmark = pytest.mark.skipif(bool(_db_reason()), reason=_db_reason() or "n/a")


def test_checkout_survives_a_backend_the_server_terminated():
    import psycopg2

    import db.connection as dbc

    conn = dbc.get_connection("om")
    pid = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
    conn.rollback()
    conn.close()                                    # back to the pool, idle

    killer = psycopg2.connect(dbc._get_postgres_dsn("om"))
    try:
        killer.autocommit = True
        with killer.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
            assert cur.fetchone()[0] is True
    finally:
        killer.close()

    with dbc.get_connection("om") as conn2:
        row = conn2.execute("SELECT pg_backend_pid() AS pid").fetchone()
    assert row["pid"] != pid, "a fresh backend, not the terminated one"
