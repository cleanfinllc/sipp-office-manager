"""The 2026-11-13 GUI sweep's front-end defects, pinned in a real browser.

Loads the real dashboard.html (Jinja-rendered, every request intercepted) into
headless Chromium with API payloads shaped like the ones production returned
when each defect was found, and asserts what the page now renders. Names are
synthetic. Any uncaught page error fails the test that caused it — the four
broken buttons were all uncaught errors nobody saw.

Run where Chromium can launch (see tests/e2e/test_ap_refresh_active_view_browser.py
for the docker command).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from jinja2 import Environment  # noqa: E402
from tests.support.browser import chromium  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BASE = "http://dash.test"
_USER = {"id": 1, "email": "t@example.com", "display_name": "T", "roles": ["admin"],
         "portfolio_roles": {}, "is_platform_admin": True, "is_api_key": False}
RFC = "Thu, 18 Jun 2026 00:00:00 GMT"

API = {
    "/api/performance/kpis": {
        "window_days": 30, "as_of": {"kpi": "2026-06-18", "capacity_factor": "2026-06-18"},
        "kpis": {"total_sites": 1, "physical_sites": 2, "avg_pr_percent": 84.1,
                 "underperformers": 1},
        "site_performance": [{"site_id": 1, "site_name": "Pine Hollow", "pr_percent": 56.6,
                              "availability_percent": 100.0, "days": 28,
                              "status": "Underperforming"}],
        "site_capacity_factors": [
            {"site_name": "Well House", "project_co": "Fairhaven Solar LLC",
             "avg_cf_pct": 10.1, "min_cf_pct": 0.0, "days": 27, "last_date": "2026-06-18"},
            {"site_name": "Civic Annex", "project_co": "Fairhaven Solar LLC",
             "avg_cf_pct": 31.7, "min_cf_pct": 5.1, "days": 28, "last_date": "2026-06-18"}]},
    "/api/performance/underperformers": {"sites": [
        {"site_name": "Fairhaven", "pr_percent": 71.5, "expected_pr_percent": None}],
        "window_days": 30, "threshold_pr_percent": 80.0},
    "/api/monitoring/pr": {"records": [{"record_date": RFC, "site_name": "Pine Hollow",
                                        "pr_percent": 56.6, "availability_percent": 99.5,
                                        "actual_kwh": 1234.4, "expected_kwh": 2180.0},
                                       {"record_date": "2026-06-17", "site_name": "Fairhaven",
                                        "pr_percent": None, "availability_percent": None,
                                        "actual_kwh": None, "expected_kwh": 900.0}],
                           "window_days": 30},
    "/api/billing/rates": {"rates": [{"project_co": "Fairhaven Solar LLC",
                                      "customer_name": "City of Fairhaven",
                                      "rate_usd_kwh": 0.185, "effective_date": "2025-02-15",
                                      "status": "Active"}]},
    "/api/billing/true-up": {"true_ups": [
        {"project_co": "Fairhaven Solar LLC", "settlement_year": 2026, "settlement_month": 10,
         "billed_kwh": 84210.4, "actual_kwh": 81930.0, "variance_kwh": -2280.4},
        {"project_co": "Pine Hollow Solar LLC", "settlement_year": 2026, "settlement_month": 9,
         "billed_kwh": 320150.0, "actual_kwh": None, "variance_kwh": None}]},
    "/api/finance/debt": [{"project_co": "EX 1 Solar LLC", "facility_type": "Term Loan",
                           "lender": "Example Leasing", "principal": 2500000,
                           "current_balance": 1987654.32, "rate_pct": 6.85,
                           "maturity_date": "2034-05-15", "status": "active"}],
    "/api/finance/budget": {"categories": [
        {"category": "O&M / Service", "budgeted": 0, "actual": 31789.91},
        {"category": "Insurance", "budgeted": 0, "actual": 950}]},
    "/api/finance/reserves": {"reserves": [
        {"project_co": "EX 1 Solar LLC", "reserve_type": "DSCR Reserve",
         "required_balance": None, "current_balance": 12100.50, "shortfall": 0,
         "status": "UNKNOWN", "as_of": "2026-06-13", "age_days": 153},
        {"project_co": "Maplewood Ave Solar LLC", "reserve_type": "lease_reserve_A",
         "required_balance": 18650, "current_balance": 9100.25, "shortfall": 9549.75,
         "status": "SHORTFALL", "as_of": "2026-11-05", "age_days": 8}]},
    "/api/storage/registry": [{"storage_id": 7, "project_co": "R1001", "manufacturer": "Tesla",
                               "model": "Powerwall 2", "capacity_kwh": 13.5, "power_kw": 5.0,
                               "status": "active", "cycle_count": None, "soh_pct": None,
                               "install_date": "2019-03-14"}],
    "/api/storage/scenarios": [{"id": 1, "project_co": "Riverton Solar LLC",
                                "name": "300.0kW-4.0h", "created_at": "2026-08-04T06:21:16+00:00",
                                "inputs": {"peak_kw": 1200.0, "tariff": {"avg_spread_usd_kwh": 0.2}},
                                "outputs": {"npv_usd": -301234.0, "power_kw": 300.0,
                                            "energy_kwh": 1200.0, "payback_years": 13.5,
                                            "note": 'has "quotes" and <tags>'}}],
    "/api/contracts": [{"project_co": "Riverton Solar LLC", "contract_type": "ppa",
                        "counterparty": "City of Riverton", "start_date": "2021-05-17",
                        "end_date": "2046-05-17", "end_date_derived": True, "term_years": 25,
                        "status": "active", "rate": "$0.1250/kWh"}],
    "/api/om/pm": {"work_orders": [
        {"work_order_id": 77, "site_name": "Pine Hollow Solar LLC", "pm_type": "Wasp Treatment",
         "assigned_technician": "Acme Pest", "scheduled_date": "2026-08-04",
         "status": "Overdue", "days_overdue": 101},
        {"work_order_id": 78, "site_name": "Pine Hollow Solar LLC", "pm_type": "Panel Washing",
         "assigned_technician": "Panel Polishers", "scheduled_date": "2027-01-29",
         "status": "Scheduled", "days_overdue": 0}]},
    "/api/ap/summary": {"by_status": {"pending_approval": {"count": 35, "amount": 41000.0},
                                      "review": {"count": 237, "amount": 0}},
                        "open_count": 35, "open_amount": 41000.0, "review_count": 237,
                        "total_rows": 339},
    "/api/ap/invoices": [{"id": i, "vendor_name": "Heliodyne", "invoice_number": str(i),
                          "amount_due": 10.0, "status": "review", "due_date": None,
                          "days_open": 2, "days_until_due": None} for i in range(200)],
    "/api/system": {"version": "1.0.0", "dashboard_started_at": "2026-11-13T18:42:00",
                    "scheduler_started_at": None, "scheduler_kind": "cloud_scheduler"},
    "/api/system/jobs": {"warehouse": {"last_run": "2026-11-13T15:11:00", "status": "ok"},
                         "rag_index": {"last_run": "2026-11-13T11:02:00", "status": "ok"},
                         "all": {"warehouse": {"last_run": "2026-11-13T15:11:00", "status": "ok"},
                                 "rag_index": {"last_run": "2026-11-13T11:02:00", "status": "ok"},
                                 "kpi_compute": {"last_run": "2026-10-27T07:26:00", "status": "ok"}}},
    "/api/inverters": {
        "totals": {"total": 6, "normal": 5, "warning": 1, "critical": 0, "unknown": 0},
        "inverters": {
            "NJ": [{"id": "Inv 1", "site": "Riverton", "status": "normal", "incident_note": None}],
            "CO": [{"id": f"Inv {n}", "site": "Pine Hollow", "status": "normal",
                    "incident_note": None} for n in (1, 2, 3)],
            "ZZ": [{"id": "Inv 1", "site": "Fairhaven", "status": "warning",
                    "incident_note": "1 open ticket(s)"}],
            "UNASSIGNED": [{"id": "Inv 1", "site": "Maplewood", "status": "normal",
                            "incident_note": None}],
            "TX": []}},
    "/api/finance/report-packs": [{"id": 28, "pack_type": "lender_pdf", "project_co": "all_portfolio",
                                   "period": "2026-10", "generated_at": "Wed, 11 Nov 2026 03:36:00 GMT",
                                   "notes": "Bank PDF"}],
}


def _html():
    tpl = Environment(autoescape=False).from_string(
        (ROOT / "dashboard" / "templates" / "dashboard.html").read_text())
    return tpl.render(csrf_token=lambda: "TOK", current_user_json=json.dumps(_USER),
                      splash_ms=0)


@pytest.fixture(scope="module")
def browser(request):
    with chromium(request) as b:
        yield b


@pytest.fixture
def dash(browser):
    ctx = browser.new_context()
    page = ctx.new_page()
    errors, calls = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    html = _html()

    def handler(route):
        url = route.request.url
        if url.rstrip("/") == BASE:
            return route.fulfill(status=200, content_type="text/html", body=html)
        if not url.startswith(BASE):
            return route.fulfill(status=200, content_type="application/javascript", body="")
        path = url[len(BASE):].split("?")[0]
        calls.append(path)
        if path.startswith("/api/finance/report-packs/") and path.endswith("/download"):
            return route.fulfill(status=404, content_type="application/json",
                                 body=json.dumps({"error": "file unavailable: not in the file store"}))
        return route.fulfill(status=200, content_type="application/json",
                             body=json.dumps(API.get(path, {})))

    page.route("**/*", handler)
    page.goto(BASE + "/")
    page.wait_for_function("typeof switchPerfSubTab === 'function'")
    page.wait_for_timeout(300)
    errors.clear()
    yield page, errors, calls
    ctx.close()


def _text(page, selector):
    return page.evaluate("(s) => (document.querySelector(s) || {}).textContent || ''", selector)


def _wait_text(page, selector, needle):
    page.wait_for_function(
        "([s, n]) => ((document.querySelector(s) || {}).textContent || '').includes(n)",
        arg=[selector, needle], timeout=5000)


def test_performance_reads_the_daily_feeds_and_labels_an_idle_one(dash):
    page, errors, calls = dash
    page.evaluate("switchPerfSubTab('monitoring-pr')")
    _wait_text(page, "#perf-sub-content", "Pine Hollow")
    assert "2026-06-18" in _text(page, "#perf-sub-content")
    assert "unknown" in _text(page, "#perf-sub-content"), "a day with no PR must not read as 0"
    assert "2,180" in _text(page, "#perf-sub-content")
    assert "GMT" not in _text(page, "#perf-sub-content")
    before = calls.count("/api/monitoring/pr")
    page.evaluate("document.querySelector('#tab-performance button[onclick*=\"switchPerfSubTab(window._perfSubTab\"]').click()")
    page.wait_for_timeout(300)
    assert calls.count("/api/monitoring/pr") == before + 1, "Refresh did not reload the open sub-view"
    page.evaluate("switchPerfSubTab('kpis')")
    # The headline strip says how fresh the daily feed is; one that stopped
    # (the mock ends 2026-06-18) is labelled, not shown as current.
    _wait_text(page, "#perf-kpi-strip", "STALE")
    assert "d old" in _text(page, "#perf-kpi-strip")
    # Capacity factor per physical site, lowest first.
    cf = _text(page, "#perf-cf-table")
    assert cf.index("Well House") < cf.index("Civic Annex")
    assert "10.1" in cf and "Fairhaven Solar LLC" in cf
    assert errors == []


def test_underperformers_have_no_dash_percent(dash):
    page, errors, _ = dash
    page.evaluate("switchPerfSubTab('underperform')")
    _wait_text(page, "#perf-sub-content", "Fairhaven")
    assert "—%" not in _text(page, "#perf-sub-content")
    assert errors == []


def test_billing_refresh_works_and_an_unread_logger_is_unknown(dash):
    page, errors, calls = dash
    page.evaluate("switchBillingSubTab('trueup')")
    _wait_text(page, "#billing-sub-content", "2026-09")
    text = _text(page, "#billing-sub-content")
    assert "unknown — no logger data" in text and "-320,150" not in text
    assert "2026-10" in text and "-2,280" in text
    before = calls.count("/api/billing/true-up")
    page.evaluate("document.querySelector('#tab-billing button[onclick*=\"switchBillingSubTab(window._billSubTab\"]').click()")
    page.wait_for_timeout(300)
    assert calls.count("/api/billing/true-up") == before + 1
    page.evaluate("switchBillingSubTab('rates')")
    _wait_text(page, "#billing-sub-content", "City of Fairhaven")
    assert errors == []


def test_scenario_details_opens_a_modal_instead_of_throwing(dash):
    page, errors, _ = dash
    page.evaluate("loadStorageScenarios()")
    _wait_text(page, "#storage-scenarios-table", "300.0kW-4.0h")
    row = _text(page, "#storage-scenarios-table")
    assert "1200" in row and "Riverton" in row            # capacity + project company
    page.evaluate("document.querySelector('#storage-scenarios-table button').click()")
    page.wait_for_timeout(200)
    assert page.evaluate("document.getElementById('detail-modal').open") is True
    meta = _text(page, "#detail-modal-meta")
    assert "npv_usd: -301234" in meta and "tariff.avg_spread_usd_kwh: 0.2" in meta
    assert 'has "quotes" and <tags>' in meta               # rendered as text
    assert page.evaluate("document.querySelector('#detail-modal-meta tags')") is None
    assert errors == []


def test_finance_strip_loads_on_every_view_and_no_budget_is_not_a_saving(dash):
    page, errors, _ = dash
    page.evaluate("switchFinanceSubTab('budget')")
    _wait_text(page, "#finance-kpi-strip", "Debt Instruments")
    assert "Loading" not in _text(page, "#finance-kpi-strip")
    assert "$1,987,654" in _text(page, "#finance-kpi-strip")
    _wait_text(page, "#fin-sub-content", "no budget set")
    text = _text(page, "#fin-sub-content")
    assert "No budget has been entered" in text and "0%" not in text
    green = page.evaluate("[...document.querySelectorAll('#fin-sub-content td')]"
                          ".filter(td => td.style.color === 'rgb(74, 222, 128)').length")
    assert green == 0, "spend against no budget must not be painted as favourable"
    assert errors == []


def test_reserves_show_when_the_balance_was_measured(dash):
    page, errors, _ = dash
    page.evaluate("switchFinanceSubTab('reserves')")
    _wait_text(page, "#fin-sub-content", "Balance as of")
    text = _text(page, "#fin-sub-content")
    assert "2026-06-13" in text and "153 d old" in text
    assert "2026-11-05" in text and "8 d old" not in text
    assert errors == []


def test_pack_download_failure_stays_on_the_page_and_says_why(dash):
    page, errors, _ = dash
    page.evaluate("switchFinanceSubTab('packs')")
    _wait_text(page, "#fin-sub-content", "lender_pdf")
    assert "2026-11-11" in _text(page, "#fin-sub-content")
    page.evaluate("document.querySelector('#fin-sub-content a[onclick*=\"downloadReportPack\"]').click()")
    page.wait_for_timeout(400)
    assert page.url.rstrip("/") == BASE, "the click navigated away from the dashboard"
    assert "not in the file store" in page.evaluate("document.body.textContent")
    assert errors == []


def test_storage_registry_shows_the_nameplate_and_dashes_for_unknowns(dash):
    page, errors, _ = dash
    page.evaluate("loadStorageConsole()")
    _wait_text(page, "#storage-registry-table", "Powerwall 2")
    row = page.evaluate("[...document.querySelectorAll('#storage-registry-table td')].map(td => td.textContent)")
    assert row[1:5] == ["Tesla", "Powerwall 2", "13.5", "5.0"]
    assert row[6:9] == ["—", "—", "2019-03-14"]          # cycles, SOH unknown; plain date
    assert "13.5 kWh" in _text(page, "#storage-kpi-strip")
    assert errors == []


def test_contracts_pm_and_system_panels(dash):
    page, errors, _ = dash
    page.evaluate("loadContracts()")
    _wait_text(page, "#contracts-table", "City of Riverton")
    c = _text(page, "#contracts-table")
    assert "2046-05-17" in c and "(from term)" in c and "active" in c and "$0.1250/kWh" in c
    assert "1" == page.evaluate("document.querySelectorAll('#contracts-kpi-strip .om-kpi-num')[1].textContent")

    page.evaluate("switchOmFieldSubTab('pm')")
    _wait_text(page, "#om-field-sub-content, #omf-sub-content, #tab-om-field", "Wasp Treatment")
    pm = _text(page, "#tab-om-field")
    assert "Overdue 101 d" in pm and "2027-01-29" in pm

    page.evaluate("loadSystem()")
    _wait_text(page, "#system-meta", "scheduler")
    assert "scheduler: Cloud Scheduler" in _text(page, "#system-meta")
    page.evaluate("loadSystemJobs()")
    _wait_text(page, "#system-jobs-grid", "kpi_compute")
    assert "days ago" in _text(page, "#system-jobs-grid")
    assert errors == []


def test_ap_kpis_come_from_the_database_summary_not_the_visible_rows(dash):
    page, errors, _ = dash
    page.evaluate("_apFilter = 'all'; loadApConsole()")
    _wait_text(page, "#ap-kpi-strip", "Pending Approval")
    nums = page.evaluate("[...document.querySelectorAll('#ap-kpi-strip .om-kpi-num')].map(e => e.textContent)")
    assert nums[0] == "35" and nums[1] == "35", nums       # not the 200 rows on screen
    assert "237" in nums and "$41,000" in nums
    assert "200 of 339" in _text(page, "#ap-invoice-count")
    assert errors == []


def test_fmt_day_handles_every_shape_the_api_sends(dash):
    page, _, _ = dash
    got = page.evaluate("[fmtDay('Sat, 15 Feb 2025 00:00:00 GMT'), fmtDay('2026-06-18'),"
                        " fmtDay('2026-06-18T07:00:00+00:00'), fmtDay(null), fmtDay(''), fmtDay('n/a')]")
    assert got == ["2025-02-15", "2026-06-18", "2026-06-18", "—", "—", "n/a"]


def test_inverter_matrix_groups_by_the_regions_the_api_returns(dash):
    """The page listed three state codes and drew a card for each of those
    only, so a site anywhere else was invisible (and the API filed it under the
    first of the three). The cards now follow the data: largest region first,
    a state code spelled out, an unknown code shown as stored, a site with no
    region labelled as such, and no card for an empty region."""
    page, errors, _calls = dash
    page.evaluate("switchTab('inverters')")
    _wait_text(page, "#inv-states", "Units)")
    titles = page.evaluate(
        "() => [...document.querySelectorAll('#inv-states .uppercase')]"
        ".map(e => e.textContent.trim())")
    assert titles == ["Colorado (3 Units)", "New Jersey (1 Units)",
                      "Region not set (1 Units)", "ZZ (1 Units)"]
    assert page.evaluate("document.querySelectorAll('#inv-states .inv-node').length") == 6
    assert errors == []
