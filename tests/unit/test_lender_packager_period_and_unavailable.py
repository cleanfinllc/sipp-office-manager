"""WS11 item 9: lender pack period, binding status, UNAVAILABLE sections."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def pack():
    spec = importlib.util.spec_from_file_location(
        "_lender_packager_ws11",
        ROOT / "modules/lender-packager/scripts/run_lender_packager.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_lender_packager_ws11"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Conn:
    """Answers the pack's finance/office_manager queries by SQL fragment."""

    def __init__(self, responders):
        self.r = responders

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        for key, rows in self.r.items():
            if key in sql:
                return _Rows(rows)
        return _Rows([])


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


def _month_rows(year_months, cfads=7_000.0, ds=5_000.0, freq="annual", cov=1.2):
    return [{"project_co": "Test Solar LLC", "period_year": y, "period_month": m,
             "cfads": cfads, "debt_service": ds, "dscr": round(cfads / ds, 2),
             "covenant_min": cov, "breach": False, "measurement_freq": freq,
             "indicative": freq != "monthly"} for (y, m) in year_months]


def _collect(pack, monkeypatch, dscr_rows, period, perf_error=None):
    cov = [{"project_co": "Test Solar LLC", "min_dscr": 1.2}]
    conn = _Conn({"FROM dscr_results": dscr_rows, "FROM covenants c JOIN": cov,
                  "SELECT project_co, MAX(threshold)": cov})
    monkeypatch.setattr(pack, "get_connection", lambda db: conn)
    import core.finance.performance_report as pr
    if perf_error:
        def boom(**kw):
            raise RuntimeError(perf_error)
        monkeypatch.setattr(pr, "guarantee_compliance", boom)
    else:
        monkeypatch.setattr(pr, "guarantee_compliance", lambda **kw: [])
    monkeypatch.setattr(pr, "expected_vs_actual",
                        lambda **kw: {"rows": [], "totals": {}, "portfolio": {}})
    return pack.collect_data(period, "portfolio", project_cos=["Test Solar LLC"])


def _months(end_y, end_m, n):
    from core.finance.period import trailing_months
    return trailing_months(end_y, end_m, n)


def test_period_bounds_the_dscr_rows(pack, monkeypatch):
    rows = list(reversed(_month_rows(_months(2026, 10, 14))))   # newest first, to 2026-10
    rep = _collect(pack, monkeypatch, rows, "2026-06")
    assert max((d["period_year"], d["period_month"]) for d in rep["dscr"]) == (2026, 6)
    assert rep["dscr_compliance"][0]["period_end"] == "2026-06"


def test_full_year_annual_covenant_is_binding_pass(pack, monkeypatch):
    rows = list(reversed(_month_rows(_months(2026, 10, 12))))
    c = _collect(pack, monkeypatch, rows, "2026-10")["dscr_compliance"][0]
    assert c["status"] == "PASS" and c["dscr"] == 1.4 and c["window_months"] == 12
    assert c["monthly_indicator"] == 1.4


def test_short_history_is_insufficient_not_pass(pack, monkeypatch):
    # 3 months of a 1.4x monthly reading used to print PASS on an annual covenant
    rows = list(reversed(_month_rows(_months(2026, 10, 3))))
    c = _collect(pack, monkeypatch, rows, "2026-10")["dscr_compliance"][0]
    assert c["status"] == "INSUFFICIENT DATA" and len(c["missing_months"]) == 9
    assert c["dscr"] is None


def test_no_covenant_is_not_pass(pack, monkeypatch):
    rows = list(reversed(_month_rows(_months(2026, 10, 12), cov=None)))
    conn = _Conn({"FROM dscr_results": rows})
    monkeypatch.setattr(pack, "get_connection", lambda db: conn)
    import core.finance.performance_report as pr
    monkeypatch.setattr(pr, "guarantee_compliance", lambda **kw: [])
    monkeypatch.setattr(pr, "expected_vs_actual",
                        lambda **kw: {"rows": [], "totals": {}, "portfolio": {}})
    rep = pack.collect_data("2026-10", "portfolio", project_cos=["Test Solar LLC"])
    assert rep["dscr_compliance"][0]["status"] == "NO COVENANT"
    assert all(d["pass"] == "unassessed" for d in rep["dscr"])


def test_failed_section_is_listed_unavailable(pack, monkeypatch):
    rows = list(reversed(_month_rows(_months(2026, 10, 12))))
    rep = _collect(pack, monkeypatch, rows, "2026-10", perf_error="om_db down")
    assert rep["unavailable"] == {"guarantees": "om_db down"}


def test_narrative_does_not_say_no_guarantees_configured_when_failed(pack, monkeypatch):
    seen = {}

    def fake(system, user):
        seen["user"] = user
        return "ok"
    import core.gemini_helper as gh
    monkeypatch.setattr(gh, "call_gemini_text", fake)
    pack.generate_narrative({"unavailable": {"guarantees": "om_db down"}, "guarantees": [],
                             "dscr_compliance": []}, "2026-10", "portfolio")
    assert "UNAVAILABLE" in seen["user"] and "none configured" not in seen["user"]


def test_pdf_prints_unavailable_not_none_configured(pack, tmp_path):
    pytest.importorskip("reportlab")
    out = tmp_path / "p.pdf"
    pack.generate_pdf({"unavailable": {"guarantees": "om_db down"}, "guarantees": [],
                       "dscr_compliance": [], "performance_12mo": {}},
                      "n", "2026-10", "portfolio", out)
    assert out.exists()
    src = (ROOT / "modules/lender-packager/scripts/run_lender_packager.py").read_text()
    assert "UNAVAILABLE" in src and "NOT a statement" in src


def test_period_argument_is_applied_and_validated(pack, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["x", "--period", "2026-13"])
    assert pack.main() == 2
    monkeypatch.setattr("sys.argv", ["x", "--period", "2999-01"])
    assert pack.main() == 2
    assert "has not closed" in capsys.readouterr().out
