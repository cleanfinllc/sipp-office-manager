"""The SLA engine against the REAL sla_targets table (production defect 2026-11-12).

The engine queried columns the table never had; every call raised, a blanket
except returned [], and /api/om/sla-clocks answered an empty list while the case
agent logged a CRITICAL traceback per case. Mocks agreed with the code; only a
real table could disagree. Skips with a named reason without the test stack.
"""
from __future__ import annotations

import os

import pytest

psycopg2 = pytest.importorskip("psycopg2")

PORT = int(os.environ.get("SIPP_TEST_DB_PORT", "15434"))
DSN = dict(host="127.0.0.1", port=PORT, user="sipp_app", password="sipp_local",
           dbname="om_db", connect_timeout=3)
VENDOR = "__sla_engine_test_vendor"
SITE = "__sla_engine_test_site"


@pytest.fixture()
def seeded():
    try:
        conn = psycopg2.connect(**DSN)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"test Postgres not reachable on 127.0.0.1:{PORT}: {exc}")

    def cleanup(cur):
        cur.execute("DELETE FROM incident_tracker WHERE ae_site_name = %s", (SITE,))
        cur.execute("DELETE FROM sla_targets WHERE vendor_id IN "
                    "(SELECT vendor_id FROM vendor_contacts WHERE company_name = %s)", (VENDOR,))
        cur.execute("DELETE FROM vendor_contacts WHERE company_name = %s", (VENDOR,))

    with conn.cursor() as cur:
        cleanup(cur)
        cur.execute("INSERT INTO vendor_contacts (company_name, dispatch_email) "
                    "VALUES (%s,'v@example.com') RETURNING vendor_id", (VENDOR,))
        vendor_id = cur.fetchone()[0]
        cur.execute("INSERT INTO sla_targets (vendor_id, priority, response_hours, "
                    "arrival_hours, resolution_hours) VALUES (%s,'HIGH_PRIORITY',4,24,72) "
                    "RETURNING sla_id", (vendor_id,))
        sla_id = cur.fetchone()[0]
        cur.execute("INSERT INTO incident_tracker (ae_site_name, ae_inverter_name, device_type, "
                    "fault_type, status, priority, vendor_id, detected_at) VALUES "
                    "(%s,'INV','inverter','comms','DISPATCHED','HIGH_PRIORITY',%s, "
                    " NOW() - INTERVAL '15 hours') RETURNING incident_id", (SITE, vendor_id))
        incident_id = cur.fetchone()[0]
    conn.commit()
    yield conn, vendor_id, sla_id, incident_id
    conn.rollback()
    with conn.cursor() as cur:
        cleanup(cur)
    conn.commit()
    conn.close()


def test_targets_are_read_from_the_real_columns(seeded):
    from core.monitoring.sla_engine import sla_targets_for_vendor
    from db.connection import CompatibleConnection

    conn, vendor_id, sla_id, _ = seeded
    rows = sla_targets_for_vendor(CompatibleConnection(conn), vendor_id)
    assert [r["sla_id"] for r in rows if r["vendor_id"] == vendor_id] == [sla_id]
    assert rows[0]["arrival_hours"] == 24


def test_clocks_are_computed_for_a_real_incident(seeded):
    from core.monitoring.sla_engine import compute_sla_clocks
    from db.connection import CompatibleConnection

    conn, vendor_id, sla_id, incident_id = seeded
    clocks = {c["incident_id"]: c for c in compute_sla_clocks(conn=CompatibleConnection(conn))}
    assert incident_id in clocks, "no clock for an open incident with a target"
    c = clocks[incident_id]
    assert c["sla_id"] == sla_id
    assert c["response_status"] == "BREACHED" and c["onsite_status"] == "WARNING"


def test_the_case_file_reads_the_sla_without_a_traceback(seeded, caplog):
    from core.om_case.case_file import Connections, build_case_file
    from db.connection import CompatibleConnection

    conn, vendor_id, sla_id, incident_id = seeded
    case = build_case_file(incident_id, conns=Connections(om=CompatibleConnection(conn)),
                           mail=None)
    assert any(t["sla_id"] == sla_id for t in case.vendor.get("sla_targets") or [])
    assert not any("SLA" in f and "unavailable" in f for f in case.facts), case.facts
    assert "Traceback" not in caplog.text


def test_the_sla_clocks_route_answers_with_clocks(seeded, monkeypatch):
    import core.monitoring.sla_engine as sla_engine
    from db.connection import CompatibleConnection

    conn, _vendor, _sla, incident_id = seeded
    wrapped = CompatibleConnection(conn)
    wrapped.close = lambda: None                        # the fixture owns it
    monkeypatch.setattr(sla_engine, "get_connection", lambda name: wrapped)
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "0")
    from dashboard.app import app
    app.config["TESTING"] = True
    with app.test_client() as client:
        body = client.get("/api/om/sla-clocks").get_json()
    assert any(c["incident_id"] == incident_id for c in body), \
        "the route answered [] — the production symptom"
