"""Defects found by the 2026-11-13 production GUI sweep.

Each test names the screen and what it showed. The server-side rules are
exercised directly; the page is checked structurally (which function a button
calls, that no inline handler can be a syntax error) because those were the
actual failures.
"""
from __future__ import annotations

import importlib.util
import re
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HTML = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text(encoding="utf-8")


# ── Page structure ───────────────────────────────────────────────────────────

def _defined_functions() -> set[str]:
    names = set(re.findall(r"\bfunction\s+([A-Za-z_$][\w$]*)\s*\(", HTML))
    names |= set(re.findall(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function|\()", HTML))
    names |= set(re.findall(r"window\.([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?function", HTML))
    return names


def test_every_static_onclick_calls_a_function_that_exists():
    """Performance and Billing "Refresh" called loadPerformanceKpis() /
    loadBillingRates(), which had been renamed: ReferenceError on every click."""
    defined = _defined_functions()
    builtins = {"document", "window", "event", "this", "if", "return", "alert", "confirm",
                "setTimeout", "location", "history", "navigator", "console"}
    missing = set()
    for handler in re.findall(r'onclick="([^"]+)"', HTML):
        if "'+" in handler or "${" in handler or "+'" in handler:
            continue                      # built in JS at run time, checked below
        m = re.match(r"\s*([A-Za-z_$][\w$]*)\s*\(", handler)
        if m and m.group(1) not in defined and m.group(1) not in builtins:
            missing.add(m.group(1))
    assert not missing, f"onclick handlers call undefined functions: {sorted(missing)}"


def test_no_inline_handler_embeds_json_in_a_double_quoted_attribute():
    """Storage → Scenarios "Details" built onclick="alert(JSON.stringify("…"))":
    the JSON's own quotes ended the attribute — SyntaxError on all 18 rows."""
    assert not re.search(r'onclick="[^"]*JSON\.stringify\(\s*\'\s*\+\s*JSON\.stringify', HTML)
    assert "showScenarioDetail(" in HTML and "function showScenarioDetail" in HTML


def test_no_alert_is_used_to_show_details():
    assert not re.search(r'onclick="alert\(', HTML)


def test_finance_kpi_strip_loads_for_every_sub_view():
    """The strip said "Loading…" forever unless the Debt view was opened."""
    body = HTML.split("function switchFinanceSubTab(sub) {", 1)[1].split("\n}\n", 1)[0]
    assert "loadFinKpis()" in body


def test_dates_go_through_one_formatter():
    """Asset Terms sliced an RFC-1123 date to "Mon, 01 Se"; tables printed
    "Thu, 18 Jun 2026 00:00:00 GMT"."""
    assert "function fmtDay(" in HTML
    assert not re.search(r"String\([a-z]+&&?[a-z.]*_date\)\.slice\(0,\s*10\)", HTML)
    assert "(r.record_date||'—')" not in HTML and "(row.report_date||'—')" not in HTML


def test_pack_download_does_not_navigate_away():
    assert 'href="/api/finance/report-packs/' not in HTML
    assert "function downloadReportPack" in HTML


def test_ap_kpis_are_not_counted_from_the_visible_list():
    body = HTML.split("async function _renderApKpis(invoices) {", 1)[1].split("\n}\n", 1)[0]
    assert "/api/ap/summary" in body and "invoices.length}</div><div class=\"om-kpi-lbl\">Total Open" not in body


# ── Server rules ─────────────────────────────────────────────────────────────

def test_contract_status_end_and_rate_are_derived_from_terms():
    """Contracts showed "0 active" of 15 with End/Status/Rate blank although
    terms carried term_years and rate_per_kwh."""
    from dashboard.blueprints.finance import enrich_contract
    today = date(2026, 11, 13)
    c = enrich_contract({"start_date": date(2021, 5, 17), "end_date": None,
                         "terms": {"term_years": 25, "rate_per_kwh": 0.1250}}, today)
    assert (c["end_date"], c["end_date_derived"], c["status"]) == ("2046-05-17", True, "active")
    assert c["rate"] == "$0.1250/kWh"
    soon = enrich_contract({"start_date": "2002-01-01", "terms": '{"term_years": 25}'}, today)
    assert soon["status"] == "expiring_soon"
    assert enrich_contract({"start_date": "2000-01-01", "end_date": "2020-01-01", "terms": {}},
                           today)["status"] == "expired"
    assert enrich_contract({"start_date": "2030-01-01", "terms": None}, today)["status"] == "upcoming"
    blank = enrich_contract({"start_date": None, "end_date": None, "terms": "not json"}, today)
    assert blank["status"] is None and blank["end_date"] is None     # unknown stays unknown


class _Store:
    def __init__(self, files):
        self.files, self.asked = files, []

    def read_bytes(self, path):
        self.asked.append(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]


@pytest.mark.parametrize("recorded", [
    "lender_reports/pack_2026-10.xlsx",                 # store-relative (xlsx rows)
    "/app/output/lender_reports/pack_2026-10.xlsx",     # the JOB container's path (pdf rows)
])
def test_report_pack_is_served_from_the_file_store(recorded):
    """All 26 packs 404'd: the dashboard looked on its own disk for a file the
    job wrote to ITS disk. Both recorded shapes resolve by name in the store."""
    from dashboard.blueprints.finance import load_report_pack
    store = _Store({"lender_reports/pack_2026-10.xlsx": b"PK"})
    data, name, why = load_report_pack(recorded, store=store)
    assert (data, name, why) == (b"PK", "pack_2026-10.xlsx", "")


def test_a_missing_pack_says_why_and_cannot_escape_the_store_folder():
    from dashboard.blueprints.finance import load_report_pack
    data, _name, why = load_report_pack("lender_reports/nope.pdf", store=_Store({}))
    assert data is None and "file store" in why
    store = _Store({})
    load_report_pack("../../etc/passwd", store=store)
    assert store.asked == ["lender_reports/passwd"]


def test_lender_packager_records_the_store_path_for_the_pdf_and_degrades_on_upload_failure():
    src = (ROOT / "modules" / "lender-packager" / "scripts" / "run_lender_packager.py").read_text()
    assert "(pack_owner, period, pdf_ref," in src and "str(pdf_path)," not in src.split("lender_pdf", 1)[1][:200]
    assert "return 2 if (unavailable or upload_error) else 0" in src


def _load_trueup():
    path = ROOT / "modules" / "meter-trueup" / "scripts" / "run_meter_trueup.py"
    spec = importlib.util.spec_from_file_location("run_meter_trueup_gui", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_trueup_writer_stores_unknown_not_zero():
    """September 2026 stored logger_kwh = 0 for five LLCs and the page showed
    -100%. No logger day in the month is unknown."""
    src = (ROOT / "modules" / "meter-trueup" / "scripts" / "run_meter_trueup.py").read_text()
    assert '"logger_kwh": None if (not log_val and not n_days) else round(log_val, 2)' in src
    assert "(r[\"logger_kwh\"] or 0) > 0" in src          # the filter survives a None
    assert "'unknown' if lk is None" in src                # and so does the summary line
    assert _load_trueup().compute_variance(1200.0, 0.0, 0, 30) == (None, None)


def test_durable_config_object_name_is_the_path_the_entrypoint_restores():
    """Vendor-map edits were written to the container's disk and lost on the
    next restart. The durable copy must land where cloud-entrypoint.sh copies
    FROM: the same path relative to the repo, under config/."""
    from core import durable_config
    p = ROOT / "config" / "local" / "modules" / "ap-checker" / "vendor-map.json"
    assert durable_config.object_name(p) == "config/local/modules/ap-checker/vendor-map.json"
    with pytest.raises(ValueError):
        durable_config.object_name(ROOT / "modules" / "ap-checker" / "vendor-map.json")


def test_durable_config_is_a_no_op_without_a_bucket_and_raises_on_upload_failure(monkeypatch):
    import sys
    import types
    from core import durable_config
    p = ROOT / "config" / "local" / "x.json"
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    assert durable_config.persist(p, {"a": 1}) == "local"

    uploaded = {}

    class _Blob:
        def __init__(self, name): self.name = name
        def upload_from_string(self, text, content_type=None): uploaded[self.name] = text

    class _Client:
        def bucket(self, name):
            return types.SimpleNamespace(blob=lambda obj: _Blob(f"{name}/{obj}"))

    fake = types.ModuleType("google.cloud.storage")
    fake.Client = _Client
    monkeypatch.setitem(sys.modules, "google.cloud.storage", fake)
    import google.cloud
    monkeypatch.setattr(google.cloud, "storage", fake, raising=False)
    monkeypatch.setenv("GCS_BUCKET", "bkt")
    assert durable_config.persist(p, {"a": 1}) == "gs://bkt/config/local/x.json"
    assert '"a": 1' in uploaded["bkt/config/local/x.json"]

    def boom(self, *a, **k): raise RuntimeError("403")
    monkeypatch.setattr(_Blob, "upload_from_string", boom)
    with pytest.raises(RuntimeError):
        durable_config.persist(p, {"a": 1})


def test_underperformer_endpoint_filters_and_debt_balance_is_as_of_today():
    perf = (ROOT / "dashboard" / "blueprints" / "performance.py").read_text()
    assert "if not is_underperformer(pr_pct, exp_pct):" in perf
    fin = (ROOT / "dashboard" / "blueprints" / "finance.py").read_text()
    lateral = fin.split("def api_finance_debt", 1)[1].split("def ", 1)[0]
    assert "payment_date <= CURRENT_DATE" in lateral, (
        "the balance must be the latest schedule row on or before today — the "
        "last row of the schedule is the maturity payment, balance 0")


# ── Found when the fixes were verified live (2026-11-13) ─────────────────────

def test_a_file_one_process_writes_and_another_reads_uses_the_configured_store():
    """Packs still 404'd after the first fix: the job has GCS_BUCKET, so the
    environment-dependent default store was the bucket there and Drive in the
    dashboard. Both sides must name the tenant's configured store."""
    import ast
    job = (ROOT / "modules" / "lender-packager" / "scripts" / "run_lender_packager.py").read_text()
    assert "get_configured_store()" in job and "get_storage_provider()" not in job
    offenders = []
    for path in sorted((ROOT / "dashboard").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "get_storage_provider"
                    and not node.args and not node.keywords):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, (
        "the dashboard must not use the environment-dependent default store — "
        f"use get_configured_store(): {offenders}")


def test_configured_store_passes_the_tenant_storage_config(monkeypatch):
    from core.providers.storage import factory
    seen = {}
    monkeypatch.setattr(factory, "get_storage_provider", lambda cfg=None: seen.setdefault("cfg", cfg))
    monkeypatch.setattr("core.config_loader.get_config", lambda name: {"backend": "gdrive"})
    factory.get_configured_store()
    assert seen["cfg"] == {"backend": "gdrive"}


def test_the_dashboard_service_gets_the_config_bucket():
    """Without GCS_BUCKET the dashboard can neither restore nor persist
    run-time config edits (core/durable_config)."""
    infra = (ROOT / "infra" / "gcp" / "__main__.py").read_text()
    service = infra.split('gcp.cloudrunv2.Service("sipp-dashboard"', 1)[1].split("gcp.cloudrunv2.Job", 1)[0]
    assert 'ServiceTemplateContainerEnvArgs(name="GCS_BUCKET", value=gcs_bucket_name)' in service


def test_stale_badge_never_prints_nan():
    """Cash showed "NaN d old": a Postgres text timestamp ending "+00" is not
    a Date() the browser accepts."""
    assert "isNaN(days)" in HTML.split("function staleBadge(", 1)[1][:200]
    assert "ft.slice(0, 19).replace(' ', 'T')" in HTML


# ── Performance reads the two DAILY feeds only ──────────────────────────────

class _CfConn:
    """Stands in for the om connection: returns cf_daily_summary aggregates."""

    def __init__(self, rows):
        self.rows, self.sql, self.params = rows, None, None

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params
        return self

    def fetchall(self):
        return self.rows


_CF_ROWS = [
    {"site_name": "Well House", "project_co": "Fairhaven Solar LLC",
     "avg_cf": 10.14, "min_cf": 0.0, "days": 27, "last_date": "2026-11-11"},
    {"site_name": "Orphan Site", "project_co": None,
     "avg_cf": None, "min_cf": None, "days": 0, "last_date": None},
    {"site_name": "Pine Hollow", "project_co": "Pine Hollow Solar LLC",
     "avg_cf": 31.66, "min_cf": 5.1, "days": 28, "last_date": "2026-11-12"},
]


def test_site_capacity_factors_reads_the_daily_cf_feed():
    from dashboard.blueprints.performance import WINDOW_DAYS, site_capacity_factors
    conn = _CfConn(_CF_ROWS)
    out = site_capacity_factors(conn)
    assert "cf_daily_summary" in conn.sql and conn.params == [WINDOW_DAYS]
    # report_date is TEXT in that table: compared as a date, never as a string.
    assert "report_date::date" in conn.sql
    assert [r["site_name"] for r in out] == ["Well House", "Orphan Site", "Pine Hollow"]
    assert out[0]["avg_cf_pct"] == 10.1 and out[0]["min_cf_pct"] == 0.0
    # No reading is unknown, not 0%.
    assert out[1]["avg_cf_pct"] is None and out[1]["last_date"] is None


def test_site_capacity_factors_scope_hides_other_and_unmapped_sites():
    from dashboard.blueprints.performance import site_capacity_factors
    out = site_capacity_factors(_CfConn(_CF_ROWS), llcs={"Pine Hollow Solar LLC"})
    assert [r["site_name"] for r in out] == ["Pine Hollow"]


def test_performance_endpoints_read_only_the_daily_feeds():
    """Both Performance endpoints name a daily table and nothing else that
    holds performance numbers — a one-off report table once outranked them."""
    perf = (ROOT / "dashboard" / "blueprints" / "performance.py").read_text()
    om = (ROOT / "dashboard" / "blueprints" / "om.py").read_text()
    kpis = perf[perf.index("def api_performance_kpis"):perf.index("def site_capacity_factors")]
    assert "performance_kpi_daily" in kpis and "site_capacity_factors(conn" in kpis
    mon = om[om.index("def api_monitoring_pr"):om.index('"/api/monitoring/correlations"')]
    froms = set(re.findall(r"\b(?:FROM|JOIN)\s+([a-z_]+)", mon))
    assert froms == {"performance_kpi_daily", "site_registry"}, froms


def test_om_migration_chain_is_linear_after_the_removed_revisions():
    vdir = ROOT / "migrations" / "om_db" / "versions"
    revs, downs = {}, []
    for f in vdir.glob("*.py"):
        text = f.read_text()
        rev = re.search(r'^revision(?::[^=]+)?\s*=\s*["\']([^"\']+)["\']', text, re.M).group(1)
        down = re.search(r'^down_revision(?::[^=]+)?\s*=\s*(?:["\']([^"\']+)["\']|None)', text, re.M).group(1)
        revs[rev] = down
        downs.append(down)
    assert all(d is None or d in revs for d in downs), "a revision points at one that is gone"
    assert len([d for d in downs if d is None]) == 1
    assert len(downs) == len(set(downs)), "two revisions share a parent (branch)"


def test_header_count_and_underperformer_list_share_one_rule():
    from dashboard.blueprints.performance import UNDERPERFORM_PR_PCT, is_underperformer
    assert is_underperformer(UNDERPERFORM_PR_PCT - 0.1, None)
    assert not is_underperformer(UNDERPERFORM_PR_PCT, None)
    assert is_underperformer(88.0, 92.0), "below its own expected PR is flagged"
    assert not is_underperformer(101.0, 92.0)
    assert not is_underperformer(None, 92.0), "unknown PR is not an underperformer"
    perf = (ROOT / "dashboard" / "blueprints" / "performance.py").read_text()
    assert perf.count("is_underperformer(pr_pct, exp_pct)") == 2, "both endpoints must call it"
    page = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    assert "d.expected_pr_set?' or below expected':''" in page, (
        "the chip states the rule it counts, and only the half that can fire")


def test_pr_tables_list_project_companies_only():
    """A residential portfolio has kWh but no expected-energy baseline, so it
    can never have a PR and is left out of every PR table."""
    perf = (ROOT / "dashboard" / "blueprints" / "performance.py").read_text()
    om = (ROOT / "dashboard" / "blueprints" / "om.py").read_text()
    assert perf.count("+ _PROJECT_COMPANIES_ONLY") == 2
    assert "s.entity_type = 'spv'" in perf
    mon = om[om.index("def api_monitoring_pr"):om.index('"/api/monitoring/correlations"')]
    assert "s.entity_type = 'spv'" in mon


def test_capacity_factor_join_ignores_dash_variants():
    from dashboard.blueprints.performance import site_capacity_factors
    conn = _CfConn([])
    site_capacity_factors(conn)
    assert conn.sql.count("translate(") == 3 and "\u2013" in conn.sql
