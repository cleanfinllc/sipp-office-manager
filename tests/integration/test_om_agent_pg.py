"""The agent against real Postgres: idempotency, shadow rows, dry-run writes none.

Three properties the schema exists for:

* the same (incident, trigger, trigger_key) never runs twice;
* shadow mode writes a proposal row and changes NOTHING else;
* ``--dry-run`` writes no run and no proposal.
"""
from __future__ import annotations

import os
import sys

import pytest

psycopg2 = pytest.importorskip("psycopg2")

PORT = int(os.environ.get("SIPP_TEST_DB_PORT", "15434"))
DSN = dict(host="127.0.0.1", port=PORT, user="sipp_app", password="sipp_local",
           connect_timeout=3)
SITE = "__agent_case_test_site"
LLC = "__agent_case_test_llc"


def _connect():
    try:
        return psycopg2.connect(dbname="om_db", **DSN)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"test Postgres not reachable on 127.0.0.1:{PORT}: {exc}")


def _cleanup(cur):
    for table in ("agent_proposals", "agent_runs", "dispatch_log", "incident_evidence"):
        cur.execute(f"DELETE FROM {table} WHERE incident_id IN "
                    "(SELECT incident_id FROM incident_tracker WHERE ae_site_name = %s)",
                    (SITE,))
    cur.execute("DELETE FROM incident_tracker WHERE ae_site_name = %s", (SITE,))
    cur.execute("DELETE FROM mail_cursor WHERE provider IN ('fake', 'fake-quiet')")
    cur.execute("DELETE FROM inverter_registry WHERE site_id IN "
                "(SELECT site_id FROM site_registry WHERE project_co = %s)", (LLC,))
    cur.execute("DELETE FROM site_registry WHERE project_co = %s", (LLC,))


@pytest.fixture()
def seeded():
    conn = _connect()
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.agent_runs')")
        if cur.fetchone()[0] is None:
            pytest.skip("agent_runs is missing — apply migrations/om_db/0030")
        _cleanup(cur)
        cur.execute("INSERT INTO site_registry (project_co, short_name, entity_type, "
                    "system_kw_dc) VALUES (%s,'AGT','spv',100.0) RETURNING site_id",
                    (LLC,))
        site_id = cur.fetchone()[0]
        cur.execute("INSERT INTO inverter_registry (site_id, ae_site_name, "
                    "ae_inverter_name, model_string, rated_kw) "
                    "VALUES (%s,%s,'INV-A','MODEL-X',50.0) RETURNING inverter_id",
                    (site_id, SITE))
        inverter_id = cur.fetchone()[0]
        cur.execute("INSERT INTO incident_tracker (ae_site_name, ae_inverter_name, "
                    "site_id, inverter_id, device_type, fault_type, status, priority, "
                    "detected_at) VALUES (%s,'INV-A',%s,%s,'inverter','comms',"
                    "'MONITORING','HIGH', NOW() - INTERVAL '2 days') "
                    "RETURNING incident_id", (SITE, site_id, inverter_id))
        incident_id = cur.fetchone()[0]
    conn.commit()
    yield conn, incident_id
    with conn.cursor() as cur:
        _cleanup(cur)
    conn.commit()
    conn.close()


class _LLM:
    def __init__(self, payload):
        self.payload = payload

    def __call__(self, *, system, user, task=None):
        if 'Return {"tools"' in user:
            return {"tools": []}
        return self.payload


def _case(conn, incident_id):
    from core.om_case.case_file import Connections, build_case_file
    from db.connection import CompatibleConnection
    return build_case_file(incident_id,
                           conns=Connections(om=CompatibleConnection(conn)),
                           mail=None)


CFG = {"enabled": True, "default_mode": "shadow", "modes": {},
       "max_tool_steps": 0, "case_budget_tokens": 24000}


def test_shadow_run_writes_a_proposal_and_changes_nothing_else(seeded):
    from core.om_agent.graph import run_case
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT status, notes FROM incident_tracker WHERE incident_id = %s",
                    (incident_id,))
        status_before, notes_before = cur.fetchone()

    result = run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                      trigger="pipeline", trigger_key="run-1",
                      llm=_LLM({"actions": [{"action": "add_note",
                                             "args": {"text": "looked"}}]}))
    assert result.status == "ok"

    with conn.cursor() as cur:
        cur.execute("SELECT status, mode FROM agent_proposals WHERE incident_id = %s",
                    (incident_id,))
        rows = cur.fetchall()
        cur.execute("SELECT status, notes FROM incident_tracker WHERE incident_id = %s",
                    (incident_id,))
        status_after, notes_after = cur.fetchone()

    assert rows == [("shadow", "shadow")]
    assert (status_after, notes_after) == (status_before, notes_before), \
        "shadow mode changed the ticket"


def test_the_same_trigger_key_never_runs_twice(seeded):
    from core.om_agent.graph import run_case
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    llm = _LLM({"actions": [{"action": "no_action", "args": {"reason": "quiet"}}]})

    first = run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                     trigger="mail_message", trigger_key="m-1", llm=llm)
    second = run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                      trigger="mail_message", trigger_key="m-1", llm=llm)

    assert first.status == "ok"
    assert second.status == "skipped"
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM agent_runs WHERE incident_id = %s "
                    "AND trigger = 'mail_message'", (incident_id,))
        assert cur.fetchone()[0] == 1


def test_dry_run_writes_no_run_and_no_proposal(seeded):
    from core.om_agent.graph import run_case
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    result = run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                      trigger="manual", trigger_key="dry",
                      llm=_LLM({"actions": [{"action": "add_note",
                                             "args": {"text": "x"}}]}),
                      dry_run=True)

    assert result.run_id is None
    assert result.proposals and result.proposals[0]["allowed"] is True
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM agent_runs WHERE incident_id = %s",
                    (incident_id,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM agent_proposals WHERE incident_id = %s",
                    (incident_id,))
        assert cur.fetchone()[0] == 0



# ── Retry of a run the model never answered, stale runs, and the timer ───────

def _run_rows(conn, incident_id):
    with conn.cursor() as cur:
        cur.execute("SELECT status, error, model, prompt_tokens FROM agent_runs "
                    "WHERE incident_id = %s ORDER BY run_id", (incident_id,))
        return cur.fetchall()


def test_a_run_the_model_never_answered_is_retried_under_the_same_key(seeded):
    """It used to hold its trigger key, and the mail cursor had already moved on."""
    from core.om_agent.executor import LLM_UNAVAILABLE
    from core.om_agent.graph import run_case
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)

    down = run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                    trigger="mail_message", trigger_key="m-retry",
                    llm=lambda **kw: None)
    assert down.status == "degraded"
    assert _run_rows(conn, incident_id)[0][:2] == ("degraded", LLM_UNAVAILABLE)

    up = run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                  trigger="mail_message", trigger_key="m-retry",
                  llm=_LLM({"actions": [{"action": "no_action",
                                         "args": {"reason": "q"},
                                         }], "_usage": {"prompt_tokens": 11,
                                                        "model": "m"}}))
    assert up.status == "ok", up
    rows = _run_rows(conn, incident_id)
    assert len(rows) == 1, "the retry must reuse the row, not add one"
    assert rows[0] == ("ok", None, "m", 11), rows


def test_a_run_that_reached_the_executor_keeps_its_key(seeded):
    from core.om_agent.graph import run_case
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    llm = _LLM({"actions": [{"action": "add_note", "args": {"text": "x"}}]})
    assert run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                    trigger="mail_message", trigger_key="m-once",
                    llm=llm).status == "ok"
    again = run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                     trigger="mail_message", trigger_key="m-once", llm=llm)
    assert again.status == "skipped"


def test_a_crashed_run_is_reclaimed_but_a_live_one_is_not(seeded):
    from core.om_agent import executor
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    first = executor.start_run(db, incident_id=incident_id, trigger="manual",
                               trigger_key="k", case_hash="h")
    assert first is not None
    conn.commit()
    # Still in flight a moment ago: another worker must not take it.
    assert executor.start_run(db, incident_id=incident_id, trigger="manual",
                              trigger_key="k", case_hash="h") is None
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("UPDATE agent_runs SET started_at = NOW() - INTERVAL '1 hour' "
                    "WHERE run_id = %s", (first,))
    conn.commit()
    assert executor.start_run(db, incident_id=incident_id, trigger="manual",
                              trigger_key="k", case_hash="h") == first


def test_a_degraded_run_does_not_block_the_cost_guard_for_a_day(seeded):
    from core.om_agent.graph import run_case
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    run_case(case=_case(conn, incident_id), conn=db, config=CFG,
             trigger="pipeline", trigger_key="p1", llm=lambda **kw: None)
    second = run_case(case=_case(conn, incident_id), conn=db, config=CFG,
                      trigger="pipeline", trigger_key="p2",
                      llm=_LLM({"actions": [{"action": "no_action",
                                             "args": {"reason": "q"}}]}))
    assert second.status == "ok", "an unanswered run was counted as 'nothing changed'"


def _agent_script():
    from pathlib import Path

    from core.script_loader import load_script
    return load_script(Path(__file__).resolve().parents[2] / "modules"
                       / "om-manager" / "scripts" / "8-case-agent.py")


class _Provider:
    name = "fake"

    def changes_since(self, cursor):
        from core.providers.mail.base import MailChanges
        return MailChanges([], "c-next", reset=False)


def test_the_poll_retries_unanswered_mail_runs_and_fires_a_timer_once(seeded, monkeypatch):
    from core.om_agent.executor import LLM_UNAVAILABLE
    from core.om_agent.graph import CaseRunResult
    from core.om_case.case_file import Connections
    from core.run_health import RunHealth
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    agent = _agent_script()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO agent_runs (incident_id, trigger, trigger_key, "
                    "status, error) VALUES (%s,'mail_message','lost-1','degraded',%s)",
                    (incident_id, LLM_UNAVAILABLE))
        cur.execute("UPDATE incident_tracker SET follow_up_at = CURRENT_DATE - 1, "
                    "follow_up_reason = 'check' WHERE incident_id = %s", (incident_id,))
    conn.commit()

    calls = []
    monkeypatch.setattr(agent, "_run_one",
                        lambda c, conns, prov, iid, trig, key, **kw:
                        calls.append((iid, trig, key)) or CaseRunResult(iid))
    health = RunHealth(name="t")
    for _ in range(2):                       # two polls
        agent.run_mail_poll(db, Connections(om=db), _Provider(),
                            dry_run=False, health=health)

    assert (incident_id, "mail_message", "lost-1") in calls, calls
    assert calls.count((incident_id, "timer",
                        __import__("datetime").date.today().isoformat())) == 1, \
        "the follow-up timer fired more than once"
    with conn.cursor() as cur:
        cur.execute("SELECT follow_up_at FROM incident_tracker WHERE incident_id = %s",
                    (incident_id,))
        assert cur.fetchone()[0] is None


# ── Second review: re-claim rules, crash isolation, timers, the empty poll ───

CFG_AUTO = {"enabled": True, "default_mode": "auto", "modes": {},
            "max_tool_steps": 0, "case_budget_tokens": 24000}


def _run_row(conn, incident_id, key):
    with conn.cursor() as cur:
        cur.execute("SELECT run_id, status, attempts, error FROM agent_runs "
                    "WHERE incident_id = %s AND trigger_key = %s", (incident_id, key))
        return cur.fetchone()


def test_a_queued_run_is_claimed_by_its_worker_without_counting_a_retry(seeded):
    from core.om_agent import executor
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    queued = executor.queue_run(db, incident_id=incident_id, trigger="manual",
                                trigger_key="q-1")
    conn.commit()
    claimed = executor.start_run(db, incident_id=incident_id, trigger="manual",
                                 trigger_key="q-1", case_hash="h")
    conn.commit()
    assert claimed == queued
    assert _run_row(conn, incident_id, "q-1")[1:3] == ("running", 1)


def test_retries_stop_at_max_attempts_and_at_the_first_attempts_age(seeded):
    """A re-claim resets started_at, so a window on it never closed."""
    from core.om_agent import executor

    conn, incident_id = seeded
    agent = _agent_script()
    from db.connection import CompatibleConnection
    db = CompatibleConnection(conn)
    with conn.cursor() as cur:
        for key, attempts, age in (("fresh", 1, "1 hour"), ("worn", executor.MAX_ATTEMPTS, "1 hour"),
                                   ("old", 1, "3 days")):
            cur.execute(
                "INSERT INTO agent_runs (incident_id, trigger, trigger_key, status, "
                "error, attempts, first_started_at, started_at) VALUES "
                "(%s,'mail_message',%s,'degraded',%s,%s, NOW() - %s::interval, NOW())",
                (incident_id, key, executor.LLM_UNAVAILABLE, attempts, age))
    conn.commit()
    keys = {r["trigger_key"] for r in agent._retryable_runs(db)
            if r["incident_id"] == incident_id}
    assert keys == {"fresh"}, keys
    # The exhausted one cannot be re-claimed either, so it reports "already ran".
    assert executor.start_run(db, incident_id=incident_id, trigger="mail_message",
                              trigger_key="worn", case_hash="h") is None
    conn.commit()
    # A re-claim counts.
    assert executor.start_run(db, incident_id=incident_id, trigger="mail_message",
                              trigger_key="fresh", case_hash="h") is not None
    conn.commit()
    assert _run_row(conn, incident_id, "fresh")[2] == 2


def test_a_reclaimed_run_does_not_repeat_an_action_it_already_executed(seeded):
    from core.om_agent import executor
    from core.om_agent.actions import args_hash
    from core.om_agent.graph import run_case
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    run_id = executor.start_run(db, incident_id=incident_id, trigger="manual",
                                trigger_key="crashy", case_hash="h")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO agent_proposals (run_id, incident_id, action, args, "
                    "args_hash, mode, status) VALUES (%s,%s,'add_note', "
                    "'{\"text\": \"looked\"}'::jsonb, %s, 'auto', 'executed')",
                    (run_id, incident_id, args_hash("add_note", {"text": "looked"})))
        cur.execute("UPDATE incident_tracker SET notes = 'first pass' "
                    "WHERE incident_id = %s", (incident_id,))
        cur.execute("UPDATE agent_runs SET started_at = NOW() - INTERVAL '1 hour' "
                    "WHERE run_id = %s", (run_id,))       # the crash left it running
    conn.commit()

    result = run_case(case=_case(conn, incident_id), conn=db, config=CFG_AUTO,
                      trigger="manual", trigger_key="crashy",
                      llm=_LLM({"actions": [{"action": "add_note",
                                             "args": {"text": "looked"}}]}))
    assert result.run_id == run_id, "the stale run was not re-claimed"
    assert result.proposals[0]["status"] == "blocked"
    with conn.cursor() as cur:
        cur.execute("SELECT notes FROM incident_tracker WHERE incident_id = %s",
                    (incident_id,))
        assert cur.fetchone()[0] == "first pass", "the note was written twice"


class _OneMessage:
    name = "fake"

    def changes_since(self, cursor):
        from core.providers.mail.base import MailChanges
        return MailChanges(["m-bad"], "c-after", reset=False)

    def get_message(self, mid, include_body=False):
        from types import SimpleNamespace
        return SimpleNamespace(thread_id="thr-agent-test")


def test_one_crashing_case_is_recorded_retryable_and_the_poll_carries_on(seeded, monkeypatch):
    import core.om_case.case_file as case_file
    from core.om_agent.executor import CRASH_PREFIX
    from core.om_case.case_file import Connections
    from core.run_health import RunHealth
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    with conn.cursor() as cur:
        cur.execute("UPDATE incident_tracker SET gmail_thread_id = 'thr-agent-test' "
                    "WHERE incident_id = %s", (incident_id,))
    conn.commit()

    def boom(*a, **k):
        raise RuntimeError("case build exploded")

    monkeypatch.setattr(case_file, "build_case_file", boom)
    agent = _agent_script()
    health = RunHealth(name="t")
    results = agent.run_mail_poll(db, Connections(om=db), _OneMessage(),
                                  dry_run=False, health=health)

    assert [r.status for r in results] == ["failed"]
    row = _run_row(conn, incident_id, "m-bad")
    assert row[1] == "failed" and row[3].startswith(CRASH_PREFIX), row
    assert health.exit_code() == 2
    with conn.cursor() as cur:
        cur.execute("SELECT cursor FROM mail_cursor WHERE provider = 'fake'")
        assert cur.fetchone()[0] == "c-after", "the cursor did not advance"
    retry = [r for r in agent._retryable_runs(db) if r["incident_id"] == incident_id]
    assert [r["trigger_key"] for r in retry] == ["m-bad"]


def test_a_timer_the_model_never_answered_keeps_its_date(seeded, monkeypatch):
    from core.om_agent.graph import CaseRunResult
    from core.om_case.case_file import Connections
    from core.run_health import RunHealth
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    with conn.cursor() as cur:
        cur.execute("UPDATE incident_tracker SET follow_up_at = CURRENT_DATE "
                    "WHERE incident_id = %s", (incident_id,))
    conn.commit()
    agent = _agent_script()
    monkeypatch.setattr(agent, "_run_one",
                        lambda c, conns, prov, iid, trig, key, **kw:
                        CaseRunResult(iid, status="degraded", reason="LLM unavailable"))
    agent.run_mail_poll(db, Connections(om=db), _Provider(), dry_run=False,
                        health=RunHealth(name="t"))
    with conn.cursor() as cur:
        cur.execute("SELECT follow_up_at FROM incident_tracker WHERE incident_id = %s",
                    (incident_id,))
        assert cur.fetchone()[0] is not None, "an unhandled timer was cleared"


class _Quiet:
    name = "fake-quiet"

    def changes_since(self, cursor):
        from core.providers.mail.base import MailChanges
        return MailChanges([], "c-quiet", reset=False)


def test_an_empty_poll_is_a_noop_and_still_advances_the_cursor(seeded, monkeypatch, capsys):
    from core.om_case.case_file import Connections
    from core.run_health import NOOP_MARKER, RunHealth
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    agent = _agent_script()
    monkeypatch.setattr(agent, "_retryable_runs", lambda c: [])   # global table
    results = agent.run_mail_poll(db, Connections(om=db), _Quiet(), dry_run=False,
                                  health=RunHealth(name="t"))
    assert results.noop is True and list(results) == []
    with conn.cursor() as cur:
        cur.execute("SELECT cursor FROM mail_cursor WHERE provider = 'fake-quiet'")
        assert cur.fetchone()[0] == "c-quiet"

    # End to end through main(): the marker the supervisor keys on, exit 0.
    monkeypatch.setattr(agent, "connections", lambda: Connections(om=db))
    monkeypatch.setattr(agent, "mail_provider", lambda: _Quiet())
    monkeypatch.setattr(sys, "argv", ["8-case-agent.py"])
    assert agent.main() == 0
    assert any(line.startswith(NOOP_MARKER)
               for line in capsys.readouterr().out.splitlines())


# ── Third review: crash counting, disabled agent, migration, AP noop ─────────

def test_crashes_before_the_run_starts_count_against_the_attempt_cap(seeded):
    """record_crash never passed through start_run's counter: attempts stayed 1 and
    the case was retried for the whole 48 h window instead of MAX_ATTEMPTS."""
    from core.om_agent import executor
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    agent = _agent_script()
    for _ in range(executor.MAX_ATTEMPTS + 1):
        executor.record_crash(db, incident_id=incident_id, trigger="mail_message",
                              trigger_key="pre-start", error="build failed")
        conn.commit()
    row = _run_row(conn, incident_id, "pre-start")
    assert row[2] >= executor.MAX_ATTEMPTS, row
    assert not any(r["incident_id"] == incident_id and r["trigger_key"] == "pre-start"
                   for r in agent._retryable_runs(db)), "retried past the cap"


def test_a_queued_rows_first_crash_is_its_first_attempt_not_a_second(seeded):
    from core.om_agent import executor
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    executor.queue_run(db, incident_id=incident_id, trigger="manual", trigger_key="q-crash")
    conn.commit()
    executor.record_crash(db, incident_id=incident_id, trigger="manual",
                          trigger_key="q-crash", error="boom")
    conn.commit()
    assert _run_row(conn, incident_id, "q-crash")[2] == 1


def test_a_disabled_agent_keeps_the_follow_up_date_and_closes_the_queued_row(seeded, monkeypatch):
    from core.om_agent import executor
    from core.om_case.case_file import Connections
    from core.run_health import RunHealth
    from db.connection import CompatibleConnection
    import core.om_agent as pkg

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    with conn.cursor() as cur:
        # Yesterday, not CURRENT_DATE: the database's day is UTC and the poll's
        # "today" is the host's, so from 16:00 Pacific the database's today was
        # the poll's tomorrow and the timer was not due.
        cur.execute("UPDATE incident_tracker SET follow_up_at = CURRENT_DATE - 1 "
                    "WHERE incident_id = %s", (incident_id,))
    executor.queue_run(db, incident_id=incident_id, trigger="manual", trigger_key="off-1")
    conn.commit()

    monkeypatch.setattr(pkg, "config", lambda: {"enabled": False})
    agent = _agent_script()
    monkeypatch.setattr(agent, "_retryable_runs", lambda c: [])
    health = RunHealth(name="t")
    results = agent.run_mail_poll(db, Connections(om=db), _Provider(), dry_run=False,
                                  health=health)
    mine = [r for r in results if r.incident_id == incident_id]
    assert mine and mine[0].status == "skipped" and mine[0].handled is False
    with conn.cursor() as cur:
        cur.execute("SELECT follow_up_at FROM incident_tracker WHERE incident_id = %s",
                    (incident_id,))
        assert cur.fetchone()[0] is not None, "a disabled agent discarded a follow-up"

    # The dashboard's queued row is closed with the real reason, not left to age
    # into "never started".
    from core.om_agent.graph import run_case
    out = run_case(case=_case(conn, incident_id), conn=db, config={"enabled": False},
                   trigger="manual", trigger_key="off-1", llm=lambda **k: None)
    assert out.status == "skipped"
    row = _run_row(conn, incident_id, "off-1")
    assert row[1] == "failed" and row[3].startswith("skipped: agent disabled"), row


def test_the_migration_backfills_first_started_at_from_started_at(seeded):
    """ADD COLUMN ... DEFAULT NOW() stamped old rows with the migration time, so the
    backfill after it matched nothing. Runs the REAL migration SQL, then rolls back."""
    import importlib.util
    from pathlib import Path

    path = (Path(__file__).resolve().parents[2] / "migrations" / "om_db" / "versions"
            / "0031_agent_runs_attempts.py")
    spec = importlib.util.spec_from_file_location("m0031", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    conn, _incident_id = seeded
    sql = mod._SQL.replace("agent_runs", "mig_agent_runs")   # the real migration text
    try:
        with conn.cursor() as cur:
            # A table as it was BEFORE 0031: no attempts, no first_started_at.
            cur.execute("CREATE TEMP TABLE mig_agent_runs (run_id SERIAL PRIMARY KEY, "
                        "trigger_key TEXT, status TEXT, started_at TIMESTAMPTZ)")
            cur.execute("INSERT INTO mig_agent_runs (trigger_key, status, started_at) "
                        "VALUES ('old','failed', NOW() - INTERVAL '30 days')")
            cur.execute(sql)
            cur.execute("SELECT first_started_at = started_at, attempts, "
                        "       NOW() - first_started_at > INTERVAL '29 days' "
                        "  FROM mig_agent_runs WHERE trigger_key = 'old'")
            assert cur.fetchone() == (True, 1, True), "old rows were not backfilled"
            cur.execute("INSERT INTO mig_agent_runs (trigger_key) VALUES ('new') RETURNING "
                        "NOW() - first_started_at < INTERVAL '1 minute'")
            assert cur.fetchone()[0] is True, "the default was not restored"
            cur.execute(sql)                                  # idempotent
    finally:
        conn.rollback()


class _AP:
    """A fake AP database: invoices for a vendor no open ticket uses."""

    def __init__(self, rows):
        self.rows = rows
        self.sql = []

    def execute(self, sql, params=()):
        self.sql.append(sql)

        class _C:
            def __init__(s, rows): s.rows = rows
            def fetchall(s): return s.rows
            def fetchone(s): return s.rows[0] if s.rows else None
        return _C(self.rows if "WHERE id >" in sql else [{"max_id": 0}])


def test_ap_invoices_nobody_needs_do_not_make_a_poll_busy(seeded, monkeypatch, capsys):
    from core.om_case.case_file import Connections
    from core.run_health import RunHealth
    from db.connection import CompatibleConnection

    conn, incident_id = seeded
    db = CompatibleConnection(conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO mail_cursor (purpose, provider, mailbox, cursor) "
                    "VALUES ('om','ap_invoice','','10') "
                    "ON CONFLICT (purpose, provider, mailbox) DO UPDATE SET cursor = '10'")
    conn.commit()
    agent = _agent_script()
    monkeypatch.setattr(agent, "_retryable_runs", lambda c: [])
    ap = _AP([{"id": 11, "vendor_name": "__no_such_vendor"},
              {"id": 12, "vendor_name": "__no_such_vendor"}])
    try:
        results = agent.run_mail_poll(db, Connections(om=db, ap=ap), _Quiet(),
                                      dry_run=False, health=RunHealth(name="t"))
        assert results.noop is True and list(results) == []
        with conn.cursor() as cur:
            cur.execute("SELECT cursor FROM mail_cursor WHERE provider = 'ap_invoice'")
            assert cur.fetchone()[0] == "12", "the watermark did not move past them"
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM mail_cursor WHERE provider = 'ap_invoice'")
        conn.commit()
