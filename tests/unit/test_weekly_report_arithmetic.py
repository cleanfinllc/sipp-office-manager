"""5-report.py: TTM window, tab reconciliation, incident columns, review tab.

Invoice rows mirror invoice_history (``invoice_date`` is TEXT 'YYYY-MM-DD');
incident rows mirror ``SELECT it.*, s.project_co, v.company_name AS vendor_name``
over the real incident_tracker columns — in particular there is no
``dispatched_to`` and no ``revenue_at_risk_usd``; the column is
``revenue_at_risk_7day_usd`` and the vendor comes from vendor_contacts.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.script_loader import load_script  # noqa: E402

SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "5-report.py"
TODAY = date(2026, 11, 10)


@pytest.fixture(scope="module")
def rpt():
    return load_script(SCRIPT, "report_5_under_test")


def inv(project, when, amount, ctype="Repairs", **kw):
    return {"invoice_id": 1, "project_co": project, "project_short": None, "vendor_name": "V",
            "invoice_num": None, "invoice_date": when, "amount_usd": amount, "cost_type": ctype,
            "notes": "", "source": "qbo", **kw}


SITES = [{"project_co": "Alpha Solar LLC", "system_kw_dc": 100.0},
         {"project_co": "Beta Solar LLC", "system_kw_dc": 300.0}]


def total_row(ws):
    for row in ws.iter_rows(min_row=6):
        if row[0].value == "TOTAL":
            return [c.value for c in row]
    raise AssertionError("no TOTAL row")


# ── TTM ─────────────────────────────────────────────────────────────────────

def test_ttm_is_the_last_365_days_not_since_last_january(rpt):
    rows = [inv("Alpha Solar LLC", "2025-01-15", 1000.0),    # 22 months ago: out
            inv("Alpha Solar LLC", "2025-12-01", 200.0),     # in
            inv("Alpha Solar LLC", "2026-06-01", 50.0)]      # in
    assert rpt.ttm_total(rows, "Alpha Solar LLC", today=TODAY) == 250.0


def test_ttm_boundary_is_exactly_365_days(rpt):
    rows = [inv("A", "2025-11-10", 1.0),     # exactly 365 days ago: out
            inv("A", "2025-11-11", 2.0)]     # 364 days ago: in
    assert rpt.ttm_total(rows, "A", today=TODAY) == 2.0


# ── tab 2 == tab 3 ──────────────────────────────────────────────────────────

def test_tab2_total_equals_tab3_total_with_unmapped_project_co(rpt):
    """A project_co that is not a registry site used to be dropped from tab 2 but
    counted in tab 3, so the two tabs disagreed on the same invoices."""
    rows = [inv("Alpha Solar LLC", "2026-02-01", 100.0, "Preventative Maintenance"),
            inv("Beta Solar LLC", "2026-03-01", 200.0, "Insurance"),
            inv("Holding Co (not a site)", "2026-04-01", 40.0, "Accounting / Admin"),
            inv("Alpha Solar LLC", "2025-05-01", 7.0, "Repairs")]
    wb = openpyxl.Workbook()
    rpt.build_tab_annual_by_project(wb, rows, SITES, TODAY)
    rpt.build_tab_annual_by_type(wb, rows, {}, TODAY)
    t2, t3 = total_row(wb["Annual by Project"]), total_row(wb["Annual by Type"])
    n_years = 2
    assert t2[1:1 + n_years] == t3[1:1 + n_years] == [7.0, 340.0]
    labels = [r[0].value for r in wb["Annual by Project"].iter_rows(min_row=7)]
    assert rpt.UNMAPPED_LABEL in labels


def test_no_unmapped_row_when_every_project_is_a_site(rpt):
    rows = [inv("Alpha Solar LLC", "2026-02-01", 100.0)]
    wb = openpyxl.Workbook()
    rpt.build_tab_annual_by_project(wb, rows, SITES, TODAY)
    labels = [r[0].value for r in wb["Annual by Project"].iter_rows(min_row=7)]
    assert rpt.UNMAPPED_LABEL not in labels


def test_kw_tab_footnotes_cost_it_cannot_price_per_kw(rpt):
    rows = [inv("Alpha Solar LLC", "2026-02-01", 100.0), inv("Holding Co", "2026-02-01", 40.0)]
    wb = openpyxl.Workbook()
    rpt.build_tab_kw_trend(wb, rows, SITES, TODAY)
    text = " ".join(str(c.value) for r in wb["Cost-per-kW-Year"].iter_rows() for c in r if c.value)
    assert "$40 of cost" in text and "excluded from $/kW" in text


# ── tab 6 ───────────────────────────────────────────────────────────────────

def test_active_incidents_vendor_and_revenue_columns_are_populated(rpt):
    incident = {"priority": "HIGH_PRIORITY", "status": "DISPATCHED", "project_co": "Alpha Solar LLC",
                "ae_site_name": "Alpha", "ae_inverter_name": "Inv 3", "fault_type": "Non-working",
                "detected_at": "2026-11-01T08:00:00", "vendor_name": "Sun Repair Co",
                "quote_amount_usd": 1200.0, "revenue_at_risk_7day_usd": 840.5, "notes": ""}
    wb = openpyxl.Workbook()
    rpt.build_tab_active_incidents(wb, [incident], TODAY)
    ws = wb["Active Incidents"]
    header = {c.value: c.column for c in ws[5]}
    assert ws.cell(row=6, column=header["Vendor"]).value == "Sun Repair Co"
    assert ws.cell(row=6, column=header["Revenue @ Risk (7d)"]).value == 840.5


def test_incident_query_joins_the_vendor_and_uses_real_columns(rpt):
    captured = []

    class C:
        def execute(self, sql, params=None):
            captured.append(sql)
            return self

        def fetchall(self):
            return []

    rpt.fetch_incidents(C())
    sql = captured[0]
    assert "JOIN vendor_contacts" in sql and "company_name AS vendor_name" in sql
    assert "dispatched_to" not in sql


def test_voided_qbo_rows_are_excluded_from_the_report_query(rpt):
    captured = []

    class C:
        def execute(self, sql, params=None):
            captured.append(sql)
            return self

        def fetchall(self):
            return []

    rpt.fetch_invoices(C())
    assert "status" in captured[0] and "'active'" in captured[0]


# ── needs-review tab ────────────────────────────────────────────────────────

def test_needs_review_tab_lists_open_issues(rpt):
    issue = {"vendor_name": "BLE", "project_co": "Alpha Solar LLC", "invoice_date": "2026-03-30",
             "amount_usd": 280.0, "cost_type": "Repairs", "issue_types": "probable_duplicate",
             "action": "confirm second copy", "filename": "BLE Receipt.pdf",
             "first_seen": "2026-11-03T00:00:00"}
    wb = openpyxl.Workbook()
    rpt.build_tab_needs_review(wb, [issue], None, TODAY)
    ws = wb["Needs Review"]
    assert ws["A6"].value == "BLE" and ws["F6"].value == "probable_duplicate"


def test_needs_review_tab_says_so_when_the_queue_cannot_be_read(rpt):
    wb = openpyxl.Workbook()
    rpt.build_tab_needs_review(wb, [], "UndefinedTable: invoice_issues", TODAY)
    assert "could not be read" in wb["Needs Review"]["A6"].value


def test_fetch_open_issues_reports_an_error_instead_of_an_empty_queue(rpt):
    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("relation invoice_issues does not exist")

        def rollback(self):
            pass

    rows, err = rpt.fetch_open_invoice_issues(Broken())
    assert rows == [] and "does not exist" in err


# ── banner + dry run ────────────────────────────────────────────────────────

def test_banner_is_written_on_every_sheet(rpt, monkeypatch):
    monkeypatch.setattr(rpt, "BANNERS", ["QBO costs STALE: test"])
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    rpt.build_tab_annual_by_project(wb, [], SITES, TODAY)
    rpt.build_tab_needs_review(wb, [], None, TODAY)
    for ws in wb.worksheets:
        assert "QBO costs STALE" in ws["A4"].value


def test_dry_run_never_sends_or_drafts_mail(rpt, monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(rpt, "get_gmail_service", lambda c: sent.append("service"))
    monkeypatch.setattr(rpt, "send_or_draft_report", lambda *a, **k: sent.append("send"))
    monkeypatch.setattr(rpt, "open_db", lambda: type("C", (), {"close": lambda s: None})())
    monkeypatch.setattr(rpt, "build_report", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["5-report.py", "--dry-run", "--output", str(tmp_path / "r.xlsx")])
    rpt.main()
    assert sent == []
