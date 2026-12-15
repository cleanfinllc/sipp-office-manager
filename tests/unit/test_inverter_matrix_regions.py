"""The inverter matrix groups by the regions the rows carry.

`/api/inverters` used to build its answer from three state codes written in the
route: an inverter whose site was anywhere else was filed under the first of
them, and so was one whose site had no region at all. The dashboard then drew a
card for those three codes only. A region is data (``site_registry.region``),
so the grouping follows it, and unknown is shown as unknown.

The browser half is ``tests/e2e/test_gui_review_fixes_browser.py``.
"""
from __future__ import annotations

from flask import Flask


def _row(name, site, region, project_co="Pine Hollow Solar LLC"):
    return {"ae_inverter_name": name, "ae_site_name": site, "region": region,
            "project_co": project_co, "last_cf_status": None, "last_cf_pct": None,
            "last_cf_date": None, "site_avg_cf_pct": None, "open_incidents": 0,
            "critical_count": 0, "worst_ticket_status": None}


class _Conn:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        return self

    def fetchall(self):
        return self.rows


def _matrix(monkeypatch, rows):
    import dashboard.blueprints.om as om

    conn = _Conn(rows)
    monkeypatch.setattr(om, "get_connection", lambda name: conn)
    monkeypatch.setattr(om, "_request_scope_llcs", lambda: None)
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "0")
    with Flask(__name__).test_request_context("/api/inverters"):
        resp = om.api_inverters.__wrapped__()
    return resp.get_json(), conn


def test_every_region_in_the_rows_gets_its_own_group(monkeypatch):
    data, _ = _matrix(monkeypatch, [
        _row("Inv 1", "Pine Hollow", "CO"), _row("Inv 2", "Pine Hollow", "CO"),
        _row("Inv 1", "Riverton", "NJ"), _row("Inv 1", "Bayport", "nj ")])
    groups = {k: [i["site"] for i in v] for k, v in data["inverters"].items()}
    assert groups == {"CO": ["Pine Hollow", "Pine Hollow"], "NJ": ["Riverton", "Bayport"]}
    assert data["totals"]["total"] == 4


def test_a_site_with_no_region_is_not_filed_under_a_state(monkeypatch):
    import dashboard.blueprints.om as om

    data, _ = _matrix(monkeypatch, [_row("Inv 1", "Maplewood", None),
                                    _row("Inv 2", "Maplewood", "")])
    assert list(data["inverters"]) == [om._NO_REGION]
    assert len(data["inverters"][om._NO_REGION]) == 2


def test_an_empty_registry_is_an_empty_matrix(monkeypatch):
    data, _ = _matrix(monkeypatch, [])
    assert data["inverters"] == {} and data["totals"]["total"] == 0


def test_the_query_supplies_no_default_state(monkeypatch):
    _, conn = _matrix(monkeypatch, [])
    matrix_sql = [s for s in conn.sql if "FROM inverter_registry ir" in s]
    assert matrix_sql and all("COALESCE(s.region" not in s for s in matrix_sql)
