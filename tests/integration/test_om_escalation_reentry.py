"""An escalation to HIGH_PRIORITY must put a ticket back in front of dispatch.

Measured in production 2026-10-01: six HIGH_PRIORITY incidents sat in
``BATCH_QUEUE`` (Fairhaven Civic Annex inverters 12-14 non-working since June),
and dispatch Action 1 selects ``status='MONITORING' AND
priority='HIGH_PRIORITY'`` — so none of them could ever produce a draft, and
no vendor draft was created for 18 days while every run reported success.

Runs against real Postgres because the fix is SQL (a CASE in the UPDATE); a
fake connection would only prove the string was written.
"""
from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "om-manager" / "scripts"

# Action 1's selection, verbatim in substance (3-dispatch.py::dispatch_high_priority).
ACTION_1 = """
    SELECT incident_id FROM incident_tracker
    WHERE status = 'MONITORING'
      AND (priority = 'HIGH_PRIORITY'
           OR COALESCE(origin, 'alsoenergy') IN ('pm_scheduled', 'vendor_email'))
"""


@pytest.fixture(scope="module")
def parser():
    for p in (str(ROOT), str(SCRIPTS), str(SCRIPTS.parent)):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location("parse_ae_escalation",
                                                  SCRIPTS / "1-parse-alsoEnergy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def conn():
    from db.connection import get_connection
    try:
        c = get_connection("om")
    except Exception as exc:  # pragma: no cover - environment gate
        pytest.skip(f"om database unreachable: {exc}")
    site = f"ZZ Escalation Test {uuid.uuid4().hex[:8]}"
    c.site = site
    yield c
    c.execute("DELETE FROM incident_tracker WHERE ae_site_name = ?", (site,))
    c.commit()
    c.close()


def _insert(conn, device, status, priority):
    row = conn.execute("""
        INSERT INTO incident_tracker
            (ae_site_name, ae_inverter_name, device_type, fault_type,
             fault_details, detected_at, status, priority)
        VALUES (?, ?, 'inverter', 'Underperforming', 'CF=20%',
                '2026-06-14T00:00:00', ?, ?)
        RETURNING incident_id
    """, (conn.site, device, status, priority)).fetchone()
    conn.commit()
    return row["incident_id"]


def _get(conn, iid):
    return conn.execute("SELECT status, priority FROM incident_tracker "
                        "WHERE incident_id = ?", (iid,)).fetchone()


def _dispatchable(conn):
    return {r["incident_id"] for r in conn.execute(ACTION_1).fetchall()}


def test_non_working_reading_releases_a_queued_ticket_to_dispatch(parser, conn):
    iid = _insert(conn, "INVERTER 12", "BATCH_QUEUE", "BATCH")
    assert iid not in _dispatchable(conn)

    parser.apply_cf_incident_lifecycle(conn, {
        "ae_site_name": conn.site, "ae_inverter_name": "INVERTER 12",
        "cf_pct": 0.0, "status": "non-working", "site_avg_cf_pct": 30.0,
    }, "2026-09-30")
    conn.commit()

    row = _get(conn, iid)
    assert (row["status"], row["priority"]) == ("MONITORING", "HIGH_PRIORITY")
    assert iid in _dispatchable(conn)


def test_already_stuck_high_priority_is_released_on_next_enrich(parser, conn):
    """The six tickets already stranded in production heal on the next run."""
    iid = _insert(conn, "INVERTER 13", "BATCH_QUEUE", "HIGH_PRIORITY")
    parser.enrich_incident(conn, iid, priority="HIGH_PRIORITY")
    conn.commit()
    assert _get(conn, iid)["status"] == "MONITORING"


def test_escalation_never_touches_a_ticket_a_vendor_already_has(parser, conn):
    iid = _insert(conn, "INVERTER 14", "DISPATCHED", "BATCH")
    parser.enrich_incident(conn, iid, priority="HIGH_PRIORITY")
    conn.commit()
    assert dict(_get(conn, iid)) == {"status": "DISPATCHED",
                                     "priority": "HIGH_PRIORITY"}


def test_batch_enrich_leaves_the_queue_alone(parser, conn):
    iid = _insert(conn, "INVERTER 15", "BATCH_QUEUE", "BATCH")
    parser.enrich_incident(conn, iid, priority="BATCH")
    conn.commit()
    assert _get(conn, iid)["status"] == "BATCH_QUEUE"


def test_underperforming_reading_does_not_downgrade_high_priority(parser, conn):
    iid = _insert(conn, "INVERTER 16", "MONITORING", "HIGH_PRIORITY")
    parser.apply_cf_incident_lifecycle(conn, {
        "ae_site_name": conn.site, "ae_inverter_name": "INVERTER 16",
        "cf_pct": 12.0, "status": "underperforming", "site_avg_cf_pct": 30.0,
    }, "2026-09-30")
    conn.commit()
    assert dict(_get(conn, iid)) == {"status": "MONITORING",
                                     "priority": "HIGH_PRIORITY"}


def test_alert_enrich_does_not_downgrade_high_priority(parser, conn):
    """The alerts path passes the alert's own priority (often BATCH)."""
    iid = _insert(conn, "INVERTER 17", "BATCH_QUEUE", "HIGH_PRIORITY")
    parser.enrich_incident(conn, iid, priority="BATCH", ae_alert_id="12345")
    conn.commit()
    assert _get(conn, iid)["priority"] == "HIGH_PRIORITY"
