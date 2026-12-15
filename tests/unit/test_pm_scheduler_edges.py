"""pm_scheduler: scope warnings, per-template routing, one ticket per work order,
and a console close that completes the work order.  WS7 items 5-6.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from core.script_loader import load_script

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "pm-scheduler" / "scripts" / "run_pm_scheduler.py"


@pytest.fixture()
def pm():
    return load_script(SCRIPT, "_run_pm_scheduler_t")


class _Cur:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, log, handlers):
        self.log, self.handlers = log, handlers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        pass

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.log.append((sql, params))
        for needle, rows in self.handlers:
            if needle in sql:
                return _Cur(rows)
        return _Cur()


SITES = [
    {"site_id": 1, "project_co": "Entity1 LLC", "region": "CA"},
    {"site_id": 2, "project_co": "Entity2 LLC", "region": "IL"},
]


@pytest.mark.parametrize("scope", ["inverter", "storage", "region:ZZ", "Nobody LLC"])
def test_scope_matching_nothing_matches_no_site(pm, scope):
    assert pm._sites_for_template(scope, SITES) == []


def test_known_scopes_still_match(pm):
    assert len(pm._sites_for_template("all", SITES)) == 2
    assert [s["site_id"] for s in pm._sites_for_template("region:ca", SITES)] == [1]
    assert [s["site_id"] for s in pm._sites_for_template("Entity2 LLC, x", SITES)] == [2]


def test_generate_warns_when_a_template_schedules_nothing(pm, monkeypatch, capsys):
    log = []
    handlers = [
        ("FROM pm_templates", [{"pm_id": 9, "name": "Inverter Service", "applies_to": "inverter",
                                "cadence_months": 12, "checklist": None}]),
        ("FROM site_registry", SITES),
    ]
    monkeypatch.setattr(pm, "get_connection", lambda name: FakeConn(log, handlers))
    assert pm.generate_work_orders() == []
    out = capsys.readouterr().out
    assert "WARNING" in out and "Inverter Service" in out and "matches no site" in out


def _wo(pm_wo_id, assigned_to, name="Wasp Treatment", category=None):
    return {"pm_wo_id": pm_wo_id, "due_date": date.today() + timedelta(days=3),
            "pm_name": name, "checklist": None, "work_category": category,
            "site_id": 1, "project_co": "Entity1 LLC", "assigned_to": assigned_to}


def _raise(pm, monkeypatch, rows):
    log = []
    handlers = [
        ("FROM pm_work_orders w", rows),
        ("FROM vendor_contacts", [{"vendor_id": 4}]),
        ("INSERT INTO incident_tracker", [{"incident_id": 100}]),
    ]
    monkeypatch.setattr(pm, "get_connection", lambda name: FakeConn(log, handlers))
    n = pm.raise_tickets_for_due_work()
    return n, log


def test_work_order_matched_by_two_schedule_rows_raises_one_ticket(pm, monkeypatch):
    # LEFT JOIN pm_schedule returned the same work order once per matching row.
    n, log = _raise(pm, monkeypatch, [_wo(5, None), _wo(5, "Vendor A")])
    inserts = [p for s, p in log if s.startswith("INSERT INTO incident_tracker")]
    assert n == 1 and len(inserts) == 1
    # and the row that names a vendor wins
    assert [p for s, p in log if "FROM vendor_contacts" in s][0] == ("%Vendor A%",)


def test_template_work_category_decides_routing(pm, monkeypatch):
    _, log = _raise(pm, monkeypatch, [_wo(5, None, name="IR Scan", category="Electrical")])
    params = [p for s, p in log if s.startswith("INSERT INTO incident_tracker")][0]
    assert "Electrical" in params


def test_unset_category_keeps_todays_routing(pm):
    assert pm._work_category(_wo(1, None, name="Panel Washing - Spring")) == "Panel Washing"
    assert pm._work_category(_wo(1, None, name="Wasp Treatment")) == "Vegetation/Pest Control"
    assert pm._work_category(_wo(1, None, name="Wasp Treatment", category="  ")) == "Vegetation/Pest Control"


def test_select_reads_the_template_column_and_is_deterministic(pm, monkeypatch):
    _, log = _raise(pm, monkeypatch, [])
    sql = [s for s, _ in log if "FROM pm_work_orders w" in s][0]
    assert "t.work_category" in sql and "ORDER BY w.pm_wo_id" in sql


# ── item 6: console close completes the work order ─────────────────────────


def test_console_close_completes_the_pm_work_order(monkeypatch):
    from flask import Flask

    import dashboard.blueprints.om as om

    log = []
    monkeypatch.setattr(om, "get_connection", lambda name: FakeConn(log, []))
    # The route body is called without its decorator, so there is no logged-in
    # user: auth off is the full-scope caller the portfolio check lets through.
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "0")
    app = Flask(__name__)
    with app.test_request_context("/api/om/dispatch", method="POST",
                                  json={"incident_id": 42, "action": "close"}):
        resp = om.api_om_dispatch.__wrapped__()
    assert resp.get_json() == {"ok": True, "status": "CLOSED"}
    sqls = [(s, p) for s, p in log]
    wo = [x for x in sqls if x[0].startswith("UPDATE pm_work_orders")]
    assert len(wo) == 1
    assert "status='complete'" in wo[0][0] and wo[0][1] == (42,)
    # ordering: ticket closed first, then its work order, in the same connection
    assert sqls[0][0].startswith("UPDATE incident_tracker SET status='CLOSED'")
