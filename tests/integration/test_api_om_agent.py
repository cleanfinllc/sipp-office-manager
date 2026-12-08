"""Agent routes: roles, the 409 on a decided proposal, and re-checked approve."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

psycopg2 = pytest.importorskip("psycopg2")

PORT = int(os.environ.get("SIPP_TEST_DB_PORT", "15434"))
DSN = dict(host="127.0.0.1", port=PORT, user="sipp_app", password="sipp_local",
           connect_timeout=3)
SITE = "__agent_routes_test_site"
LLC = "__agent_routes_test_llc"
VENDOR = "__agent_routes_test_vendor"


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
    cur.execute("DELETE FROM vendor_contacts WHERE company_name = %s", (VENDOR,))
    cur.execute("DELETE FROM inverter_registry WHERE site_id IN "
                "(SELECT site_id FROM site_registry WHERE project_co = %s)", (LLC,))
    cur.execute("DELETE FROM site_registry WHERE project_co = %s", (LLC,))


@pytest.fixture()
def seeded():
    conn = _connect()
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.agent_proposals')")
        if cur.fetchone()[0] is None:
            pytest.skip("agent_proposals is missing — apply migrations/om_db/0030")
        _cleanup(cur)
        cur.execute("INSERT INTO site_registry (project_co, short_name, entity_type, "
                    "system_kw_dc) VALUES (%s,'RT','spv',100.0) RETURNING site_id",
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
        cur.execute("INSERT INTO agent_proposals (incident_id, action, args, args_hash, "
                    "rationale, mode, status) "
                    "VALUES (%s,'add_note','{\"text\":\"seed\"}'::jsonb,'h1-seed',"
                    "'seeded for the route test','propose','pending') "
                    "RETURNING proposal_id", (incident_id,))
        proposal_id = cur.fetchone()[0]
    conn.commit()
    yield conn, incident_id, proposal_id
    with conn.cursor() as cur:
        _cleanup(cur)
    conn.commit()
    conn.close()


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "0")
    from dashboard.app import app
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    with app.test_client() as c:
        yield c


def _patch_db(monkeypatch, conn, ap_conn=None):
    """Point the blueprint's get_connection at the seeded test connection.

    ``ap_conn`` is a REAL connection to ap_db. Without one, the "ap" database
    answers with a stand-in that has no ``execute``/``close``, so the case file's
    AP section silently failed into a "could not be read" fact and nothing here
    exercised an AP-dependent route (``link_ap_invoice``) at all.
    """
    import dashboard.blueprints.om as om_bp
    from db.connection import CompatibleConnection

    wrapped = CompatibleConnection(conn)
    wrapped_ap = CompatibleConnection(ap_conn) if ap_conn is not None else None
    closed = {"ap": 0}

    class _Ctx:
        def __init__(self, module):
            self.module = module

        def __enter__(self):
            return wrapped_ap if self.module == "ap" and wrapped_ap else wrapped

        def __exit__(self, *exc):
            # Keep the underlying test connection open for assertions.
            return False

        def close(self):
            if self.module == "ap":
                closed["ap"] += 1       # the route must hand its AP connection back

        def __getattr__(self, name):
            target = wrapped_ap if self.module == "ap" and wrapped_ap else wrapped
            return getattr(target, name)

    monkeypatch.setattr(om_bp, "get_connection", lambda module: _Ctx(module))
    return closed


def test_list_pending_proposals(seeded, client, monkeypatch):
    conn, incident_id, proposal_id = seeded
    _patch_db(monkeypatch, conn)

    r = client.get("/api/om/agent/proposals?status=pending")
    assert r.status_code == 200
    rows = r.get_json()["proposals"]
    assert any(p["proposal_id"] == proposal_id for p in rows)


def test_reject_then_a_second_decision_is_409(seeded, client, monkeypatch):
    conn, incident_id, proposal_id = seeded
    _patch_db(monkeypatch, conn)

    first = client.post(f"/api/om/agent/proposals/{proposal_id}/decide",
                        json={"decision": "reject"})
    assert first.status_code == 200
    assert first.get_json()["status"] == "rejected"

    second = client.post(f"/api/om/agent/proposals/{proposal_id}/decide",
                         json={"decision": "approve"})
    assert second.status_code == 409, "a decided proposal must not execute twice"


def test_case_endpoint_renders_the_case(seeded, client, monkeypatch):
    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)

    r = client.get(f"/api/om/agent/case/{incident_id}")
    assert r.status_code == 200
    body = r.get_json()
    assert body["incident_id"] == incident_id
    assert f"incident {incident_id}" in body["rendered"]


def test_approve_executes_through_the_policy(seeded, client, monkeypatch):
    """The seeded proposal is `add_note` in propose mode → approved → executed."""
    conn, incident_id, proposal_id = seeded
    _patch_db(monkeypatch, conn)
    import dashboard.blueprints.om as om_bp
    monkeypatch.setattr(om_bp, "_iap_actor",
                        lambda: "route-test@example.com", raising=False)

    r = client.post(f"/api/om/agent/proposals/{proposal_id}/decide",
                    json={"decision": "approve"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "executed"

    with conn.cursor() as cur:
        cur.execute("SELECT status, decided_by FROM agent_proposals "
                    "WHERE proposal_id = %s", (proposal_id,))
        status, decided_by = cur.fetchone()
        cur.execute("SELECT notes FROM incident_tracker WHERE incident_id = %s",
                    (incident_id,))
        notes = cur.fetchone()[0]
    assert status == "executed"
    assert decided_by == "route-test@example.com"
    assert "seed" in (notes or ""), "the approved note was not written"


def test_run_refuses_an_empty_body(seeded, client, monkeypatch):
    conn, _, _ = seeded
    _patch_db(monkeypatch, conn)
    r = client.post("/api/om/agent/run", json={})
    assert r.status_code == 400



def _notes(conn, incident_id):
    with conn.cursor() as cur:
        cur.execute("SELECT notes FROM incident_tracker WHERE incident_id = %s",
                    (incident_id,))
        return cur.fetchone()[0] or ""


def test_approving_twice_executes_once(seeded, client, monkeypatch):
    """The claim is one atomic UPDATE; the pending check used to be a separate read."""
    conn, incident_id, proposal_id = seeded
    _patch_db(monkeypatch, conn)
    url = f"/api/om/agent/proposals/{proposal_id}/decide"

    assert client.post(url, json={"decision": "approve"}).status_code == 200
    second = client.post(url, json={"decision": "approve"})
    assert second.status_code == 409
    assert _notes(conn, incident_id).count("seed") == 1, "the note was written twice"


def test_edited_args_must_be_an_object_and_leave_the_proposal_pending(seeded, client, monkeypatch):
    conn, incident_id, proposal_id = seeded
    _patch_db(monkeypatch, conn)
    r = client.post(f"/api/om/agent/proposals/{proposal_id}/decide",
                    json={"decision": "approve", "edited_args": [1, 2]})
    assert r.status_code == 400
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM agent_proposals WHERE proposal_id = %s",
                    (proposal_id,))
        assert cur.fetchone()[0] == "pending"


def test_the_humans_edited_args_are_what_execute(seeded, client, monkeypatch):
    conn, incident_id, proposal_id = seeded
    _patch_db(monkeypatch, conn)
    r = client.post(f"/api/om/agent/proposals/{proposal_id}/decide",
                    json={"decision": "approve", "edited_args": {"text": "edited by a human"}})
    assert r.status_code == 200, r.get_json()
    notes = _notes(conn, incident_id)
    assert "edited by a human" in notes and "seed" not in notes


def test_approving_a_draft_uses_the_om_mail_provider(seeded, client, monkeypatch):
    """B3: approve passed no provider, so every draft approval failed."""
    from types import SimpleNamespace

    import dashboard.blueprints.om as om_bp

    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)
    drafts = []

    class FakeProvider:
        def create_draft(self, **kw):
            drafts.append(kw)
            return SimpleNamespace(draft_id="d-1", message_id="m-1")

        def find_draft(self, subject):
            return None

    monkeypatch.setattr(om_bp, "_agent_mail_provider", lambda: FakeProvider())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO vendor_contacts (company_name, dispatch_email, "
                    "specialty) VALUES (%s,'vendor@example.com','Electrical') "
                    "RETURNING vendor_id", (VENDOR,))
        vendor_id = cur.fetchone()[0]
        cur.execute("UPDATE incident_tracker SET vendor_id = %s, status = 'DISPATCHED' "
                    "WHERE incident_id = %s", (vendor_id, incident_id))
        cur.execute("INSERT INTO agent_proposals (incident_id, action, args, args_hash, "
                    "mode, status) VALUES (%s,'draft_vendor_followup', "
                    "'{\"body_paragraph\":\"Any update?\"}'::jsonb,'h-draft','propose',"
                    "'pending') RETURNING proposal_id", (incident_id,))
        draft_proposal = cur.fetchone()[0]
    conn.commit()

    r = client.post(f"/api/om/agent/proposals/{draft_proposal}/decide",
                    json={"decision": "approve"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["status"] == "executed"
    assert len(drafts) == 1
    assert drafts[0]["to"] == "vendor@example.com", "recipient must come from vendor_contacts"
    assert not drafts[0]["subject"].startswith("SIPP"), "a vendor draft carries no internal prefix"
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM dispatch_log WHERE incident_id = %s "
                    "AND action = 'agent_followup'", (incident_id,))
        assert cur.fetchone()[0] == "draft_created"


def test_the_shadow_list_says_what_actually_happened_next(seeded, client, monkeypatch):
    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO agent_proposals (incident_id, action, args, args_hash, "
                    "mode, status, created_at) VALUES (%s,'escalate_to_human', "
                    "'{\"reason\":\"x\"}'::jsonb,'h-shadow','shadow','shadow', "
                    "NOW() - INTERVAL '1 day') RETURNING proposal_id", (incident_id,))
        shadow_id = cur.fetchone()[0]
        cur.execute("INSERT INTO dispatch_log (incident_id, action, mode, status, sent_at) "
                    "VALUES (%s,'dispatch','draft','draft_created', NOW())", (incident_id,))
    conn.commit()

    rows = client.get("/api/om/agent/proposals?status=shadow").get_json()["proposals"]
    row = next(p for p in rows if p["proposal_id"] == shadow_id)
    assert row["actual"] and row["actual"].startswith("dispatch"), row


def test_a_failing_mail_provider_marks_the_proposal_failed_and_leaves_the_db_usable(
        seeded, client, monkeypatch):
    import dashboard.blueprints.om as om_bp

    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)

    class Down:
        def create_draft(self, **kw):
            raise RuntimeError("mailbox unreachable")

        def find_draft(self, subject):
            return None

    monkeypatch.setattr(om_bp, "_agent_mail_provider", lambda: Down())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO vendor_contacts (company_name, dispatch_email, "
                    "specialty) VALUES (%s,'vendor@example.com','Electrical') "
                    "RETURNING vendor_id", (VENDOR,))
        vendor_id = cur.fetchone()[0]
        cur.execute("UPDATE incident_tracker SET vendor_id = %s, status = 'DISPATCHED' "
                    "WHERE incident_id = %s", (vendor_id, incident_id))
        cur.execute("INSERT INTO agent_proposals (incident_id, action, args, args_hash, "
                    "mode, status) VALUES (%s,'draft_vendor_followup', "
                    "'{\"body_paragraph\":\"Any update?\"}'::jsonb,'h-fail','propose',"
                    "'pending') RETURNING proposal_id", (incident_id,))
        pid = cur.fetchone()[0]
    conn.commit()

    r = client.post(f"/api/om/agent/proposals/{pid}/decide", json={"decision": "approve"})
    assert r.status_code == 409 and r.get_json()["status"] == "failed", r.get_json()
    with conn.cursor() as cur:                       # the connection still works
        cur.execute("SELECT status FROM agent_proposals WHERE proposal_id = %s", (pid,))
        assert cur.fetchone()[0] == "failed"
        cur.execute("SELECT status FROM dispatch_log WHERE incident_id = %s "
                    "AND action = 'agent_followup'", (incident_id,))
        assert cur.fetchone()[0] == "draft_failed"


# ── Ask agent is asynchronous (issue 11) ─────────────────────────────────────

def _dispatch(monkeypatch, mode="cloud", fail=False):
    import dashboard.state as state
    sent = []

    def cloud(agent_key, argv):
        if fail:
            raise RuntimeError("job API refused")
        sent.append(("cloud", agent_key, list(argv)))
        return {"status": "queued"}

    def local(agent_key, script, argv):
        sent.append(("local", agent_key, list(argv), str(script)))
        return (None, None, None)

    monkeypatch.setattr(state, "agent_dispatch_mode", lambda: mode)
    monkeypatch.setattr(state, "_trigger_cloud_run_job", cloud)
    monkeypatch.setattr(state, "_start_local_agent", local)
    return sent


def _status(client, incident_id, key):
    from urllib.parse import quote
    return client.get(f"/api/om/agent/run/status?incident_id={incident_id}"
                      f"&trigger_key={quote(key)}")


def test_ask_agent_queues_and_returns_202_without_running_the_agent(seeded, client, monkeypatch):
    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)
    sent = _dispatch(monkeypatch, "cloud")

    r = client.post("/api/om/agent/run", json={"incident_id": incident_id})
    assert r.status_code == 202, r.get_json()
    key = r.get_json()["trigger_key"]
    assert sent == [("cloud", "om_case_agent",
                     ["--incident", str(incident_id), "--trigger", "manual",
                      "--trigger-key", key, "--force"])]

    # In flight: a second click is refused, and the status says queued.
    assert client.post("/api/om/agent/run",
                       json={"incident_id": incident_id}).status_code == 409
    body = _status(client, incident_id, key).get_json()
    assert body["state"] == "queued" and body["done"] is False


def test_status_follows_the_workers_own_row_to_its_proposals(seeded, client, monkeypatch):
    from core.om_agent import executor
    from db.connection import CompatibleConnection

    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)
    _dispatch(monkeypatch, "local")
    key = client.post("/api/om/agent/run",
                      json={"incident_id": incident_id}).get_json()["trigger_key"]

    # What the worker does: claim the queued row, propose, finish.
    db = CompatibleConnection(conn)
    run_id = executor.start_run(db, incident_id=incident_id, trigger="manual",
                                trigger_key=key, case_hash="h")
    conn.commit()
    assert _status(client, incident_id, key).get_json()["state"] == "running"
    with conn.cursor() as cur:
        cur.execute("INSERT INTO agent_proposals (run_id, incident_id, action, args, "
                    "args_hash, mode, status) VALUES (%s,%s,'no_action', "
                    "'{\"reason\":\"q\"}'::jsonb,'h-run','shadow','shadow')",
                    (run_id, incident_id))
    executor.finish_run(db, run_id, status="ok",
                        usage={"prompt_tokens": 9, "output_tokens": 1, "model": "m"})
    conn.commit()

    body = _status(client, incident_id, key).get_json()
    assert body["done"] is True and body["state"] == "ok"
    assert [p["action"] for p in body["proposals"]] == ["no_action"]
    assert body["run"]["prompt_tokens"] == 9


def test_local_dispatch_runs_the_script_directly_without_force(seeded, client, monkeypatch):
    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)
    sent = _dispatch(monkeypatch, "local")
    assert client.post("/api/om/agent/run",
                       json={"incident_id": incident_id}).status_code == 202
    kind, agent_key, argv, script = sent[0]
    assert kind == "local" and "--force" not in argv
    assert script.endswith("8-case-agent.py")


def test_a_failed_dispatch_marks_the_queued_run_failed(seeded, client, monkeypatch):
    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)
    _dispatch(monkeypatch, "cloud", fail=True)
    r = client.post("/api/om/agent/run", json={"incident_id": incident_id})
    assert r.status_code == 500
    with conn.cursor() as cur:
        cur.execute("SELECT status, error FROM agent_runs WHERE incident_id = %s "
                    "AND trigger = 'manual'", (incident_id,))
        status, error = cur.fetchone()
    assert status == "failed" and error.startswith("dispatch failed")
    # ...and it does not block the next attempt.
    _dispatch(monkeypatch, "cloud")
    assert client.post("/api/om/agent/run",
                       json={"incident_id": incident_id}).status_code == 202


def test_a_queued_run_that_never_started_is_reported_and_stops_blocking(seeded, client, monkeypatch):
    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)
    _dispatch(monkeypatch, "cloud")
    key = client.post("/api/om/agent/run",
                      json={"incident_id": incident_id}).get_json()["trigger_key"]
    with conn.cursor() as cur:
        cur.execute("UPDATE agent_runs SET started_at = NOW() - INTERVAL '1 hour' "
                    "WHERE incident_id = %s AND trigger_key = %s", (incident_id, key))
    conn.commit()
    body = _status(client, incident_id, key).get_json()
    assert body["state"] == "never_started" and body["done"] is True
    assert client.post("/api/om/agent/run",
                       json={"incident_id": incident_id}).status_code == 202


def test_ask_agent_validates_the_ticket(seeded, client, monkeypatch):
    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn)
    _dispatch(monkeypatch, "cloud")
    assert client.post("/api/om/agent/run", json={"incident_id": "x"}).status_code == 400
    assert client.post("/api/om/agent/run", json={"incident_id": True}).status_code == 400
    assert client.post("/api/om/agent/run",
                       json={"incident_id": 999999999}).status_code == 404


def test_an_approval_that_crashes_is_marked_failed_not_left_approving(seeded, client, monkeypatch):
    import core.om_agent.executor as executor

    conn, incident_id, proposal_id = seeded
    _patch_db(monkeypatch, conn)

    def boom(*a, **k):
        raise RuntimeError("executor exploded")

    monkeypatch.setattr(executor, "execute_approved", boom)
    r = client.post(f"/api/om/agent/proposals/{proposal_id}/decide",
                    json={"decision": "approve"})
    assert r.status_code == 409 and r.get_json()["status"] == "failed"
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM agent_proposals WHERE proposal_id = %s",
                    (proposal_id,))
        assert cur.fetchone()[0] == "failed"


# ── A real AP connection through the route (issue: test gap) ─────────────────

AP_VENDOR = "__agent_routes_test_ap_vendor"


@pytest.fixture()
def ap_conn():
    try:
        conn = psycopg2.connect(dbname="ap_db", **DSN)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"ap_db not reachable on 127.0.0.1:{PORT}: {exc}")
    with conn.cursor() as cur:
        cur.execute("DELETE FROM invoices WHERE vendor_name = %s", (AP_VENDOR,))
        cur.execute("INSERT INTO invoices (gmail_message_id, vendor_name, invoice_number, "
                    "amount_due, status, attachment_filename) "
                    "VALUES ('__agent_routes_test', %s, 'AP-9001', 321.50, 'pending_approval', "
                    "'f.pdf') RETURNING id", (AP_VENDOR,))
        invoice_id = cur.fetchone()[0]
    conn.commit()
    try:
        yield SimpleNamespace(conn=conn, invoice_id=invoice_id)
    finally:
        conn.rollback()                  # never leave a lock behind a failed test
        with conn.cursor() as cur:
            cur.execute("DELETE FROM invoices WHERE vendor_name = %s", (AP_VENDOR,))
        conn.commit()
        conn.close()


def test_the_case_view_reads_the_ap_database_and_returns_the_connection(
        seeded, ap_conn, client, monkeypatch):
    conn, incident_id, _ = seeded
    closed = _patch_db(monkeypatch, conn, ap_conn.conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO vendor_contacts (company_name, dispatch_email, specialty) "
                    "VALUES (%s,'v@example.com','Electrical') RETURNING vendor_id", (AP_VENDOR,))
        vendor_id = cur.fetchone()[0]
        cur.execute("UPDATE incident_tracker SET vendor_id = %s WHERE incident_id = %s",
                    (vendor_id, incident_id))
    conn.commit()
    try:
        body = client.get(f"/api/om/agent/case/{incident_id}").get_json()
        assert "AP-9001" in body["rendered"], "the AP section was not read"
        assert not any("ap_db.invoices" in f for f in body["facts"]), body["facts"]
        assert closed["ap"] == 1, "the route leaked its AP connection"
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM incident_evidence WHERE incident_id = %s", (incident_id,))
            cur.execute("UPDATE incident_tracker SET vendor_id = NULL WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM vendor_contacts WHERE company_name = %s", (AP_VENDOR,))
        conn.commit()


def test_approving_link_ap_invoice_writes_the_ap_rows_facts_and_leaves_ap_alone(
        seeded, ap_conn, client, monkeypatch):
    conn, incident_id, _ = seeded
    closed = _patch_db(monkeypatch, conn, ap_conn.conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO vendor_contacts (company_name, dispatch_email, specialty) "
                    "VALUES (%s,'v@example.com','Electrical') RETURNING vendor_id", (AP_VENDOR,))
        vendor_id = cur.fetchone()[0]
        cur.execute("UPDATE incident_tracker SET vendor_id = %s, status = 'DISPATCHED' "
                    "WHERE incident_id = %s", (vendor_id, incident_id))
        cur.execute("INSERT INTO agent_proposals (incident_id, action, args, args_hash, "
                    "mode, status) VALUES (%s,'link_ap_invoice', %s::jsonb,'h-ap','propose',"
                    "'pending') RETURNING proposal_id",
                    (incident_id, '{"ap_invoice_id": %d, "amount": 321.5}' % ap_conn.invoice_id))
        pid = cur.fetchone()[0]
    conn.commit()
    try:
        r = client.post(f"/api/om/agent/proposals/{pid}/decide", json={"decision": "approve"})
        assert r.status_code == 200, r.get_json()
        with conn.cursor() as cur:
            cur.execute("SELECT kind, invoice_number, amount_usd, sender FROM "
                        "incident_evidence WHERE incident_id = %s", (incident_id,))
            assert cur.fetchone() == ("invoice", "AP-9001", 321.5, "ap_db")
            cur.execute("SELECT notes FROM incident_tracker WHERE incident_id = %s",
                        (incident_id,))
            assert "AP-9001" in cur.fetchone()[0]
        with ap_conn.conn.cursor() as cur:                      # ap_db is never written
            cur.execute("SELECT status FROM invoices WHERE id = %s", (ap_conn.invoice_id,))
            assert cur.fetchone()[0] == "pending_approval"
        assert closed["ap"] == 1
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM incident_evidence WHERE incident_id = %s", (incident_id,))
            cur.execute("UPDATE incident_tracker SET vendor_id = NULL WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM vendor_contacts WHERE company_name = %s", (AP_VENDOR,))
        conn.commit()


def test_a_link_for_an_invoice_the_ap_database_does_not_hold_is_blocked(
        seeded, ap_conn, client, monkeypatch):
    conn, incident_id, _ = seeded
    _patch_db(monkeypatch, conn, ap_conn.conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO vendor_contacts (company_name, dispatch_email, specialty) "
                    "VALUES (%s,'v@example.com','Electrical') RETURNING vendor_id", (AP_VENDOR,))
        vendor_id = cur.fetchone()[0]
        cur.execute("UPDATE incident_tracker SET vendor_id = %s, status = 'DISPATCHED' "
                    "WHERE incident_id = %s", (vendor_id, incident_id))
        cur.execute("INSERT INTO agent_proposals (incident_id, action, args, args_hash, "
                    "mode, status) VALUES (%s,'link_ap_invoice', "
                    "'{\"ap_invoice_id\": 987654321, \"amount\": 5}'::jsonb,'h-ap2',"
                    "'propose','pending') RETURNING proposal_id", (incident_id,))
        pid = cur.fetchone()[0]
    conn.commit()
    try:
        r = client.post(f"/api/om/agent/proposals/{pid}/decide", json={"decision": "approve"})
        assert r.status_code == 409 and r.get_json()["status"] == "blocked", r.get_json()
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM incident_evidence WHERE incident_id = %s", (incident_id,))
            cur.execute("UPDATE incident_tracker SET vendor_id = NULL WHERE incident_id = %s",
                        (incident_id,))
            cur.execute("DELETE FROM vendor_contacts WHERE company_name = %s", (AP_VENDOR,))
        conn.commit()
