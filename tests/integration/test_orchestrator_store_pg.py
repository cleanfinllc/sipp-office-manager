"""The orchestrator store against a REAL Postgres — what the fake cannot show.

* the jsonb round-trip (``?::jsonb`` placeholders through CompatibleConnection);
* ``claim`` is a conditional UPDATE: the second claim of one action gets
  nothing, so two Approve clicks cannot both execute;
* ``pending_keys`` sees only undecided proposals, so a decided one no longer
  blocks an identical new proposal.

The tables are TEMP copies built from the authoritative DDL in
``db/schema_postgres.sql`` (a temp table shadows the real one on its own
connection), so nothing persists and the DDL cannot drift from the test.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _db_reason() -> str:
    try:
        from db.connection import get_connection
        with get_connection("office_manager") as c:
            c.execute("SELECT 1")
        return ""
    except Exception as exc:  # pragma: no cover - environment gate
        return f"office_manager database unreachable: {exc}"


pytestmark = pytest.mark.skipif(bool(_db_reason()), reason=_db_reason() or "n/a")


def _temp_ddl(table: str) -> str:
    sql = (ROOT / "db" / "schema_postgres.sql").read_text(encoding="utf-8")
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", sql, re.S)
    assert m, f"{table} is not in db/schema_postgres.sql"
    return f"CREATE TEMP TABLE {table} ({m.group(1)}\n)"


@pytest.fixture
def conn():
    from db.connection import get_connection
    drop = "DROP TABLE IF EXISTS pg_temp.orchestrator_actions, pg_temp.orchestrator_turns"
    c = get_connection("office_manager")
    try:
        # A pooled connection keeps its session, and with it any temp table a
        # store function committed; drop before and after.
        c.execute(drop)
        c.execute(_temp_ddl("orchestrator_turns"))
        c.execute(_temp_ddl("orchestrator_actions"))
        yield c
    finally:
        c.rollback()
        c.execute(drop)
        c.commit()
        c.close()


def _decision(action="run_case_agent", args=None, mode="propose", allowed=True):
    from core.orchestrator.actions import args_hash
    from core.orchestrator.policy import Decision
    args = args or {"incident_id": 153}
    return Decision(allowed, mode, action, args, "" if allowed else "nope",
                    args_hash(action, args), "label", "why")


def test_turn_and_action_round_trip(conn):
    from core.orchestrator import store
    tid = store.record_turn(conn, session_id="s1", actor="ops", message="q", intent="x",
                            recipe="site_performance", params={"site": "a", "days": 7},
                            answer="A", sources=[{"source": "om", "checked": True}],
                            tool_trace=[], observed={"incidents": [153]},
                            usage={"prompt_tokens": 3})
    aid = store.record_action(conn, turn_id=tid, session_id="s1", decision=_decision(),
                              observed={"incidents": [153]}, proposed_by="ops")
    row = store.get_action(conn, aid)
    assert row["status"] == "proposed" and row["args"] == {"incident_id": 153}
    assert row["observed"] == {"incidents": [153]}
    turns = store.recent_turns(conn, "s1")
    assert turns[0]["params"] == {"site": "a", "days": 7}


def test_claim_succeeds_once(conn):
    from core.orchestrator import store
    aid = store.record_action(conn, turn_id=None, session_id="s", decision=_decision(),
                              observed={}, proposed_by="ops")
    first = store.claim(conn, aid, "ops")
    second = store.claim(conn, aid, "someone-else")
    assert first is not None and first["status"] == "approving"
    assert second is None
    store.finish(conn, aid, status="executed", result={"run": "k"})
    row = store.get_action(conn, aid)
    assert row["status"] == "executed" and row["result"] == {"run": "k"}
    assert row["decided_by"] == "ops"


def test_blocked_and_shadow_rows_cannot_be_claimed(conn):
    from core.orchestrator import store
    blocked = store.record_action(conn, turn_id=None, session_id="s",
                                  decision=_decision(allowed=False), observed={},
                                  proposed_by="ops")
    shadow = store.record_action(conn, turn_id=None, session_id="s",
                                 decision=_decision(mode="shadow", args={"incident_id": 9}),
                                 observed={}, proposed_by="ops")
    assert store.get_action(conn, blocked)["status"] == "blocked"
    assert store.get_action(conn, shadow)["status"] == "shadow"
    assert store.claim(conn, blocked, "ops") is None
    assert store.claim(conn, shadow, "ops") is None


def test_pending_keys_and_reject(conn):
    from core.orchestrator import store
    d = _decision()
    aid = store.record_action(conn, turn_id=None, session_id="s", decision=d, observed={},
                              proposed_by="ops")
    assert (d.action, d.args_hash) in store.pending_keys(conn)
    assert store.reject(conn, aid, "ops") is True
    assert store.reject(conn, aid, "ops") is False          # already decided
    assert (d.action, d.args_hash) not in store.pending_keys(conn)
    assert store.get_action(conn, aid)["status"] == "rejected"
