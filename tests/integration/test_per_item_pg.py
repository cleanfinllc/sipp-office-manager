"""per_item against a REAL Postgres — what the fake connection cannot show.

A server-side error (here: division by zero, standing in for a statement
timeout or deadlock) ABORTS the surrounding transaction. Without a savepoint,
every later statement — including the handler's own — raises
``InFailedSqlTransaction`` and the earlier good rows are rolled back with it.
That is the defect AP Step 2 fixed by hand; ``per_item`` is the reusable form.

Uses a TEMP table on one connection, so nothing persists.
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


def test_a_server_side_error_in_one_item_keeps_the_others():
    from core.db_items import per_item
    from core.run_health import RunHealth
    from db.connection import get_connection

    conn = get_connection("om")
    try:
        conn.execute("CREATE TEMP TABLE per_item_probe (id INT PRIMARY KEY, note TEXT)")
        health = RunHealth("probe")
        for i in (1, 2, 3):
            with per_item(conn, f"row {i}", health=health):
                conn.execute("INSERT INTO per_item_probe VALUES (?, ?)", (i, "ok"))
                if i == 2:
                    conn.execute("SELECT 1/0")          # server-side error aborts the txn
        conn.commit()
        ids = [r["id"] for r in conn.execute("SELECT id FROM per_item_probe ORDER BY id").fetchall()]
        assert ids == [1, 3], "row 2 rolled back to its savepoint; rows 1 and 3 survive"
        assert health.failed == 1 and "division by zero" in health.reasons[0]
    finally:
        conn.close()


def test_a_duplicate_key_in_one_item_does_not_poison_the_next():
    from core.db_items import per_item
    from db.connection import get_connection

    conn = get_connection("om")
    try:
        conn.execute("CREATE TEMP TABLE per_item_probe2 (id INT PRIMARY KEY)")
        conn.execute("INSERT INTO per_item_probe2 VALUES (1)")
        with per_item(conn, "dup") as r:
            conn.execute("INSERT INTO per_item_probe2 VALUES (1)")
        assert not r.ok
        with per_item(conn, "next") as r2:
            conn.execute("INSERT INTO per_item_probe2 VALUES (2)")
        assert r2.ok
        conn.commit()
        assert conn.execute("SELECT count(*) AS n FROM per_item_probe2").fetchone()["n"] == 2
    finally:
        conn.close()
