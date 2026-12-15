#!/usr/bin/env python3
"""
Lender Packager — generate compliance report packages.
Collects DSCR, reserves, P&L, and storage data into an Excel workbook
with a Gemini-generated executive narrative.
"""
import argparse
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from core.finance.dscr import FREQ_MONTHS, compute_period_dscr
from core.finance.period import is_closed, parse_period, previous_period
from core.finance.performance_report import guarantee_status_summary
from db.connection import get_connection


def _pass_state(breach, indicative, has_covenant: bool = True) -> str:
    """Four-state DSCR reading for one MONTHLY row of a lender report.

    unassessed — no covenant, or the month could not be computed (breach is
                 None). Never "pass": absence of a threshold is not compliance;
    indicative — a monthly reading against a covenant that is not tested
                 monthly (Q4), pass or fail alike. Not a covenant verdict —
                 the binding status comes from the trailing window;
    fail       — monthly-tested covenant below threshold;
    pass       — monthly-tested covenant met.
    """
    if breach is None or not has_covenant:
        return "unassessed"
    if indicative:
        return "indicative"
    return "fail" if breach else "pass"


def pack_owner_label(portfolio: str | None, scope: str) -> str:
    """What a ``report_packs`` row is filed under — never empty."""
    return (portfolio or "").strip() or f"all_{scope or 'portfolio'}"


def collect_data(period: str, scope: str, project_cos: list | None = None) -> dict:
    """Collect all data sections for the lender report.

    project_cos (Phase 9): restrict every section to those LLCs (portfolio scope).
    ``period`` (YYYY-MM | YYYY-Qn | YYYY) bounds the DSCR sections: nothing
    after the period's last month is shown, and the binding covenant status is
    measured at that month. A section that failed is listed in
    ``report["unavailable"]`` and must be printed as UNAVAILABLE.
    """
    report = {"unavailable": {}}
    p_end = parse_period(period).end
    end_ym = (p_end.year, p_end.month)

    # offset entities (owned outright, no PPA/revenue) are excluded from the
    # financial sections; they appear only in System Performance
    try:
        from core.portfolio import is_offset_entity
        offset_llcs = {e for e in (project_cos or []) if is_offset_entity(e)}
        if project_cos is None:
            # config_loader, not a hand-built path. This joined ROOT/"config"
            # directly and so read the sanitized template, where every entity is
            # CHANGE_ME and none is revenue_model "offset" — the offset
            # exclusion silently did nothing.
            from core.config_loader import get_config
            _ents = (get_config("entities") or {}).get("entities", [])
            offset_llcs = {e["legal_name"] for e in _ents
                           if e.get("revenue_model") == "offset"}
    except Exception:
        offset_llcs = set()
    report["offset_excluded"] = sorted(offset_llcs)

    def _f(rows, key="project_co"):
        allowed = None if project_cos is None else set(project_cos)
        out = []
        for r in rows:
            v = r.get(key)
            if v in offset_llcs:
                continue
            if allowed is not None and v not in allowed:
                continue
            out.append(r)
        return out

    # 1. DSCR summary (finance_db → dscr_results)
    with get_connection("finance") as conn:
        # dscr_results keys on (period_year, period_month). There is no
        # period_start/period_end/pass — that query raised UndefinedColumn on
        # every run. `pass` is also a Python keyword and a SQL reserved word;
        # the table records `breach`, so compliance is its inverse.
        rows = conn.execute(
            """SELECT project_co, period_year, period_month, cfads, debt_service,
                      dscr, covenant_min, breach, measurement_freq, indicative
               FROM dscr_results
               ORDER BY period_year DESC, period_month DESC, project_co"""
        ).fetchall()
    # RealDictRow: iterating a row yields its KEYS, so dict(zip(names, row))
    # produced {"project_co": "project_co", ...}. Convert the mapping directly.
    #
    # `pass` is deliberately three-state, never a boolean: the monitor writes
    # breach=True for a monthly reading below an annually-tested threshold, but
    # labels it indicative — reporting that to a lender as a covenant failure
    # is the exact artifact measurement_freq exists to prevent. A monthly
    # reading on an annual covenant is a warning to investigate, not a breach.
    report["dscr"] = _f([
        {
            "project_co": r["project_co"],
            "period_year": r["period_year"],
            "period_month": r["period_month"],
            "period_end": f"{r['period_year']}-{r['period_month']:02d}",
            "cfads": r["cfads"],
            "debt_service": r["debt_service"],
            "dscr": r["dscr"],
            "covenant_min": r["covenant_min"],
            "measurement_freq": r["measurement_freq"],
            "indicative": r["indicative"],
            "pass": _pass_state(r["breach"], r["indicative"],
                                r["covenant_min"] is not None),
        }
        for r in rows
        if (r["period_year"], r["period_month"]) <= end_ym
    ])

    # 1b. DSCR covenant COMPLIANCE (Phase 9 — banks): latest DSCR per LLC vs
    # the strictest min_dscr covenant on that LLC's instruments.
    with get_connection("finance") as conn:
        # Two owners and several type names. Covenants reach an entity through
        # its debt instrument (a loan) OR attached to the entity (a
        # sale-leaseback, which has no instrument). Querying only the first, and
        # only covenant_type 'min_dscr', made every leaseback covenant invisible
        # — five entities would have reported "NO COVENANT" to a lender while
        # their thresholds sat correctly in the database.
        cov_rows = conn.execute(
            """SELECT project_co, MAX(threshold) AS min_dscr FROM (
                   SELECT di.project_co, c.threshold
                   FROM covenants c JOIN debt_instruments di ON di.id = c.instrument_id
                   WHERE c.covenant_type IN ('min_dscr', 'dscr', 'rent_coverage')
                   UNION ALL
                   SELECT c.project_co, c.threshold
                   FROM covenants c
                   WHERE c.project_co IS NOT NULL
                     AND c.covenant_type IN ('min_dscr', 'dscr', 'rent_coverage')
               ) x GROUP BY project_co"""
        ).fetchall()
    covenant_by_llc = {r["project_co"]: float(r["min_dscr"]) for r in cov_rows}
    latest_dscr: dict = {}
    for d in report["dscr"]:
        latest_dscr.setdefault(d["project_co"], d)   # rows already newest-first
    by_llc_rows: dict = {}
    for d in report["dscr"]:
        by_llc_rows.setdefault(d["project_co"], []).append(d)
    compliance = []
    for llc, d in sorted(latest_dscr.items()):
        cov = covenant_by_llc.get(llc)
        freq = d.get("measurement_freq") or "quarterly"
        n = FREQ_MONTHS.get(freq, 3)
        # Q4: the binding status comes ONLY from the trailing window that
        # matches the covenant's test frequency, computed from the monthly
        # rows (sum of CFADS / sum of debt service). One strong month is not
        # an annual PASS, and a window with a missing month is not tested.
        b = compute_period_dscr(by_llc_rows[llc], end_ym[0], end_ym[1], n, cov)
        compliance.append({
            "project_co": llc, "period_end": b["end"],
            "cfads": b["cfads"], "debt_service": b["debt_service"],
            "dscr": b["dscr"], "covenant_min_dscr": cov,
            "frequency": freq, "window_months": n,
            "missing_months": b["missing"],
            "monthly_indicator": d["dscr"],
            "monthly_period": d["period_end"],
            "status": b["status"],
            "cushion_pct": round((b["dscr"] - cov) / cov * 100, 1)
            if (b["dscr"] is not None and cov) else None,
        })
    report["dscr_compliance"] = compliance

    # 1c. System performance — expected vs actual, trailing 12 months (Phase 9)
    from core.finance.performance_report import (expected_vs_actual,
                                                 guarantee_compliance)
    try:
        report["performance_12mo"] = expected_vs_actual(project_cos=project_cos,
                                                        months=12)
    except Exception as e:
        print(f"[WARN] performance section unavailable: {e}")
        report["performance_12mo"] = {"rows": [], "totals": {}, "portfolio": {}}
        report["unavailable"]["performance"] = str(e)
    try:
        report["guarantees"] = guarantee_compliance(project_cos=project_cos,
                                                    end=p_end)
    except Exception as e:
        print(f"[WARN] guarantees section unavailable: {e}")
        report["guarantees"] = []
        report["unavailable"]["guarantees"] = str(e)

    # 2. Reserve status (finance_db → reserve_accounts + reserve_balances)
    with get_connection("finance") as conn:
        rows = conn.execute(
            """SELECT ra.project_co, ra.reserve_type, ra.target_balance,
                      ra.current_balance, rb.as_of_date, rb.balance,
                      rb.contribution, rb.withdrawal, rb.interest_earned
               FROM reserve_accounts ra
               LEFT JOIN reserve_balances rb ON ra.id = rb.reserve_id
               ORDER BY ra.project_co, ra.reserve_type"""
        ).fetchall()
    report["reserves"] = _f([
        {k: r[k] for k in ["project_co", "reserve_type", "target_balance",
                   "current_balance", "as_of_date", "balance",
                   "contribution", "withdrawal", "interest_earned"]}
        for r in rows
    ])

    # 3. Warehouse P&L (office_manager_db → monthly_pnl)
    with get_connection("office_manager") as conn:
        rows = conn.execute(
            """SELECT project_co, invoice_year, invoice_month,
                      ppa_revenue, kwh_usage, om_cost, net_income
               FROM monthly_pnl
               ORDER BY invoice_year DESC, invoice_month DESC, project_co"""
        ).fetchall()
    report["pnl"] = _f([
        {k: r[k] for k in ["project_co", "invoice_year", "invoice_month",
                   "ppa_revenue", "kwh_usage", "om_cost", "net_income"]}
        for r in rows
    ])

    # 4. Storage summary (office_manager_db → fact_storage)
    with get_connection("office_manager") as conn:
        rows = conn.execute(
            """SELECT project_co, report_date, charge_kwh, discharge_kwh,
                      revenue_usd, cycles, round_trip_eff
               FROM fact_storage
               ORDER BY report_date DESC, project_co"""
        ).fetchall()
    report["storage"] = _f([
        {k: r[k] for k in ["project_co", "report_date", "charge_kwh", "discharge_kwh",
                   "revenue_usd", "cycles", "round_trip_eff"]}
        for r in rows
    ])

    # 5. Site summary (office_manager_db → site_summary)
    with get_connection("office_manager") as conn:
        rows = conn.execute(
            """SELECT project_co, short_name, customer, system_kw_dc,
                      ppa_rate_per_kwh, total_ppa_revenue, total_kwh,
                      total_om_cost, net_lifetime_income, invoice_count, open_incidents
               FROM site_summary
               ORDER BY project_co"""
        ).fetchall()
    report["sites"] = _f([
        {k: r[k] for k in ["project_co", "short_name", "customer", "system_kw_dc",
                   "ppa_rate_per_kwh", "total_ppa_revenue", "total_kwh",
                   "total_om_cost", "net_lifetime_income", "invoice_count",
                   "open_incidents"]}
        for r in rows
    ])

    return report


def generate_excel(report: dict, period: str, scope: str, output_path: Path) -> Path:
    """Generate multi-sheet Excel workbook with all report data."""
    from openpyxl import Workbook

    wb = Workbook()

    # Sheet 1: DSCR
    ws_dscr = wb.active
    ws_dscr.title = "DSCR"
    # One Period column, and the covenant it was tested against. dscr_results
    # keys on (period_year, period_month) — there is no period_start, so that
    # header sat over a permanently blank column in a lender deliverable.
    headers = ["LLC", "Period", "CFADS ($)", "Debt Service ($)",
               "DSCR", "Covenant Min", "Pass"]
    ws_dscr.append(headers)
    for row in report.get("dscr", []):
        ws_dscr.append([
            row["project_co"], str(row.get("period_end", "")),
            row.get("cfads"), row.get("debt_service"),
            row.get("dscr"), row.get("covenant_min"), row.get("pass")
        ])

    # Sheet 2: Reserves
    ws_res = wb.create_sheet("Reserves")
    ws_res.append(["LLC", "Type", "Target ($)", "Current ($)", "As Of",
                    "Balance ($)", "Contribution", "Withdrawal", "Interest"])
    for row in report.get("reserves", []):
        ws_res.append([
            row["project_co"], row["reserve_type"], row.get("target_balance"),
            row.get("current_balance"), str(row.get("as_of_date", "")),
            row.get("balance"), row.get("contribution"),
            row.get("withdrawal"), row.get("interest_earned")
        ])

    # Sheet 3: Monthly P&L
    ws_pnl = wb.create_sheet("Monthly PnL")
    ws_pnl.append(["LLC", "Year", "Month", "PPA Revenue ($)", "kWh",
                     "OM Cost ($)", "Net Income ($)"])
    for row in report.get("pnl", []):
        ws_pnl.append([
            row["project_co"], row.get("invoice_year"), row.get("invoice_month"),
            row.get("ppa_revenue"), row.get("kwh_usage"),
            row.get("om_cost"), row.get("net_income")
        ])

    # Sheet 4: Storage
    ws_stor = wb.create_sheet("Storage")
    ws_stor.append(["LLC", "Date", "Charge kWh", "Discharge kWh",
                      "Revenue ($)", "Cycles", "RTE"])
    for row in report.get("storage", []):
        ws_stor.append([
            row["project_co"], str(row.get("report_date", "")),
            row.get("charge_kwh"), row.get("discharge_kwh"),
            row.get("revenue_usd"), row.get("cycles"),
            row.get("round_trip_eff")
        ])

    # Sheet 5: Site Summary
    ws_sites = wb.create_sheet("Site Summary")
    ws_sites.append(["LLC", "Short Name", "Customer", "kW DC",
                       "PPA Rate", "Total Revenue", "Total kWh",
                       "OM Cost", "Net Lifetime", "Invoices", "Incidents"])
    for row in report.get("sites", []):
        ws_sites.append([
            row["project_co"], row.get("short_name"), row.get("customer"),
            row.get("system_kw_dc"), row.get("ppa_rate_per_kwh"),
            row.get("total_ppa_revenue"), row.get("total_kwh"),
            row.get("total_om_cost"), row.get("net_lifetime_income"),
            row.get("invoice_count"), row.get("open_incidents")
        ])

    if report.get("unavailable"):
        ws_un = wb.create_sheet("UNAVAILABLE")
        ws_un.append(["Section", "Reason (this section is missing, not empty)"])
        for section, why in report["unavailable"].items():
            ws_un.append([section, why])

    wb.save(str(output_path))
    return output_path


def generate_pdf(report: dict, narrative: str, period: str, scope: str,
                 output_path: Path) -> Path:
    """Bank-grade PDF: cover, executive narrative, DSCR covenant compliance,
    12-month expected-vs-actual system performance, PPA guarantee status."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                    Table, TableStyle, PageBreak)

    styles = getSampleStyleSheet()
    h1 = styles["Title"]
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], spaceBefore=14)
    body = styles["BodyText"]

    def tbl(data, col_widths=None, highlight_status_col=None):
        t = Table(data, colWidths=col_widths, repeatRows=1)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2b4a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTSIZE", (0, 0), (-1, -1), 7.5),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#9aa4bf")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1),
             [colors.white, colors.HexColor("#eef1f8")]),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ]
        if highlight_status_col is not None:
            for i, row in enumerate(data[1:], start=1):
                v = str(row[highlight_status_col])
                if v in ("FAIL", "breach"):
                    style.append(("TEXTCOLOR", (highlight_status_col, i),
                                  (highlight_status_col, i), colors.red))
                elif v in ("INDICATIVE", "INSUFFICIENT DATA", "UNASSESSED",
                           "NO COVENANT", "NO DEBT SERVICE SCHEDULED"):
                    # Below an annual threshold on a monthly reading — a
                    # warning, never red. Amber keeps it out of the "breach"
                    # reading while still marking it for investigation.
                    style.append(("TEXTCOLOR", (highlight_status_col, i),
                                  (highlight_status_col, i),
                                  colors.HexColor("#d97706")))
                elif v in ("PASS", "compliant"):
                    style.append(("TEXTCOLOR", (highlight_status_col, i),
                                  (highlight_status_col, i),
                                  colors.HexColor("#15803d")))
        t.setStyle(TableStyle(style))
        return t

    el = []
    el.append(Spacer(1, 1.6 * inch))
    el.append(Paragraph("Lender Compliance Report", h1))
    el.append(Paragraph(f"Scope: {scope} &nbsp;·&nbsp; Period: {period} "
                        f"&nbsp;·&nbsp; Generated: {date.today().isoformat()}",
                        styles["Heading3"]))
    el.append(Spacer(1, 0.4 * inch))
    el.append(Paragraph("Executive Summary", h2))
    for para in (narrative or "(narrative unavailable)").split("\n\n"):
        if para.strip():
            el.append(Paragraph(para.strip().replace("\n", "<br/>"), body))
    el.append(PageBreak())

    if report.get("offset_excluded"):
        el.append(Paragraph(
            "Excluded from financial sections (owned-outright offset assets, no "
            "PPA/revenue by design): " + ", ".join(report["offset_excluded"]) +
            ". These assets appear in System Performance only.", body))
    el.append(Paragraph("DSCR Covenant Compliance", h2))
    comp = report.get("dscr_compliance", [])
    if comp:
        data = [["LLC", "Test window", "CFADS", "Debt Service", "DSCR",
                 "Covenant", "Cushion %", "Status"]]
        for c in comp:
            window = f"{c.get('window_months', '')}m to {c['period_end']}"
            data.append([
                c["project_co"], window,
                f"{float(c['cfads']):,.0f}" if c["cfads"] is not None else "—",
                f"{float(c['debt_service']):,.0f}" if c["debt_service"] is not None else "—",
                f"{c['dscr']:.2f}" if c["dscr"] is not None else "—",
                f"{c['covenant_min_dscr']:.2f}" if c["covenant_min_dscr"] else "—",
                f"{c['cushion_pct']:.1f}" if c["cushion_pct"] is not None else "—",
                c["status"]])
        el.append(tbl(data, highlight_status_col=7))
    else:
        el.append(Paragraph("No DSCR results recorded for the period.", body))

    el.append(Paragraph("System Performance — Expected vs Actual (trailing 12 months)", h2))
    perf = report.get("performance_12mo", {})
    totals = perf.get("totals", {})
    unavailable = report.get("unavailable", {})
    if "performance" in unavailable:
        el.append(Paragraph(f"UNAVAILABLE — this section failed to build "
                            f"({unavailable['performance']}).", body))
    elif totals:
        data = [["LLC", "Expected kWh", "Actual kWh", "Variance %", "Months w/ data"]]
        for llc, t in sorted(totals.items()):
            data.append([llc, f"{t['expected_kwh']:,}", f"{t['actual_kwh']:,}",
                         f"{t['variance_pct']:+.1f}%" if t["variance_pct"] is not None else "—",
                         t["months_with_actuals"]])
        p = perf.get("portfolio", {})
        data.append(["PORTFOLIO TOTAL", f"{p.get('expected_kwh', 0):,}",
                     f"{p.get('actual_kwh', 0):,}",
                     f"{p.get('variance_pct'):+.1f}%" if p.get("variance_pct") is not None else "—", ""])
        el.append(tbl(data))
        el.append(Paragraph(
            "Expected energy basis: weather-adjusted expected energy from the "
            "PowerTrack PV model (per actual month's measured irradiance); static "
            "P50 baseline used only for months without weather-adjusted data.", body))
    else:
        el.append(Paragraph("No baseline data available.", body))

    el.append(Paragraph("PPA Production Guarantee Status", h2))
    guars = report.get("guarantees", [])
    if "guarantees" in unavailable:
        el.append(Paragraph(f"UNAVAILABLE — this section failed to build "
                            f"({unavailable['guarantees']}). This is NOT a statement "
                            f"that no guarantees are configured.", body))
    elif guars:
        data = [["LLC", "Model", "Window", "Measured kWh",
                 "Target kWh", "Basis", "Attainment %", "Shortfall kWh", "Status"]]
        for g in guars:
            model = g.get("guarantee_model", "fixed")
            if g.get("guarantee_rate") is not None:
                model += f" @{g['guarantee_rate']:.0%}"
            data.append([g["project_co"], model,
                         g["measurement"], f"{g['measured_kwh']:,}",
                         f"{g['target_kwh']:,}",
                         g.get("target_basis", "—"),
                         f"{g['attainment_pct']:.1f}" if g["attainment_pct"] is not None else "—",
                         f"{g['shortfall_kwh']:,}",
                         g["status"]])
        el.append(tbl(data, highlight_status_col=8))
        el.append(Paragraph(
            "Guarantee model 'meor_weather_adjusted' (MEOR-Guarantee): target = "
            "weather-adjusted expected energy (PowerTrack PV model, embodying "
            "FEO x MGHI/FGHI) x contractual Guarantee Rate, per Exhibit 5. Months "
            "without weather-adjusted data use the executed/modeled contract-year "
            "MEOR schedule (basis: 'schedule').", body))
    else:
        el.append(Paragraph("No production guarantees configured.", body))

    doc = SimpleDocTemplate(str(output_path), pagesize=letter,
                            title=f"Lender Compliance Report {period}")
    doc.build(el)
    return output_path


def generate_narrative(report: dict, period: str, scope: str) -> str:
    """Generate executive narrative via Gemini."""
    try:
        from core.gemini_helper import call_gemini_text
        from core.prompts import render

        dscr_count = len(report.get("dscr", []))
        # Binding statuses only (trailing window per covenant frequency). A
        # monthly indicator or an unassessed entity is never "passing".
        from collections import Counter
        comp_counts = Counter(c["status"] for c in report.get("dscr_compliance", []))
        dscr_pass = comp_counts.get("PASS", 0)
        dscr_breakdown = ", ".join(f"{n} {k.lower()}" for k, n in sorted(comp_counts.items()))
        pnl_rows = len(report.get("pnl", []))
        site_count = len(report.get("sites", []))

        # Distinguish "no DSCR data recorded" from "covenant failures", and a
        # section that failed from one with nothing configured — a bank reads
        # those very differently. The wording for each case is part of the
        # prompt (config/prompts/lender_narrative_user.md); only the values
        # are computed here.
        perf = report.get("performance_12mo", {}).get("portfolio", {}) or {}
        has_baseline = bool(perf.get("expected_kwh"))
        guars = report.get("guarantees", [])
        unavailable = report.get("unavailable", {})
        guarantees_unavailable = "guarantees" in unavailable

        system = render("lender_narrative_system")
        user = render(
            "lender_narrative_user",
            scope=str(scope),
            period=str(period),
            site_count=site_count,
            dscr_count=dscr_count,
            dscr_breakdown=dscr_breakdown,
            dscr_pass=dscr_pass,
            performance_unavailable="performance" in unavailable,
            has_baseline=has_baseline,
            expected_kwh=f"{perf.get('expected_kwh', 0):,}" if has_baseline else "",
            actual_kwh=f"{perf.get('actual_kwh', 0):,}" if has_baseline else "",
            variance_pct=str(perf.get("variance_pct")) if has_baseline else "",
            guarantees_unavailable=guarantees_unavailable,
            guarantees_error=(str(unavailable["guarantees"])
                              if guarantees_unavailable else ""),
            guarantee_summary=("" if guarantees_unavailable
                               else guarantee_status_summary(guars)),
            pnl_rows=pnl_rows,
            reserve_count=len(report.get("reserves", [])),
            storage_count=len(report.get("storage", [])),
        )
        narrative = call_gemini_text(system, user)
        return narrative or "Narrative generation unavailable — data collected successfully."

    except Exception as e:
        return f"Narrative generation skipped ({e}) — data collected successfully."


def main():
    parser = argparse.ArgumentParser(description="Lender Report Packager")
    parser.add_argument("--scope", choices=["spv", "portfolio"], default="portfolio")
    parser.add_argument("--period", help="Period (YYYY-MM or YYYY-Qn)")
    parser.add_argument("--portfolio", default="",
                        help="Portfolio config id from portfolios.json — scopes every "
                             "section. Blank = all LLCs.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    today = date.today()
    if args.period:
        try:
            parsed = parse_period(args.period)
        except ValueError as exc:
            print(f"[ERROR] {exc}")
            return 2
        if not is_closed(parsed.end.year, parsed.end.month, today):
            print(f"[ERROR] period {args.period} has not closed; refusing to report it")
            return 2
        period = parsed.label
    else:
        py, pm = previous_period(today)
        period = f"{py}-{pm:02d}"

    project_cos = None
    if args.portfolio:
        from core.portfolio import llc_names_for_portfolio
        project_cos = llc_names_for_portfolio(args.portfolio)
        print(f"[INFO] Portfolio scope {args.portfolio}: {len(project_cos)} LLCs")
        if not project_cos:
            # An unknown id silently produced an empty report that still looked
            # like a lender package. Fail loudly and name the valid ids.
            from core.config_loader import get_config
            valid = [p.get("id") for p in (get_config("portfolios") or {}).get("portfolios", [])]
            print(f"[ERROR] Portfolio '{args.portfolio}' matches no LLCs. "
                  f"Valid ids: {valid or '(none configured)'}")
            return 1

    print(f"=== Lender Packager — {args.scope} — {period} ===")

    # Collect data from all databases
    report = collect_data(period, args.scope, project_cos=project_cos)
    print(f"[INFO] Collected: {len(report.get('dscr', []))} DSCR, "
          f"{len(report.get('reserves', []))} reserves, "
          f"{len(report.get('pnl', []))} PnL, "
          f"{len(report.get('sites', []))} sites")

    if args.dry_run:
        print(f"[DRY RUN] Would generate {args.scope} report for {period}")
        print(f"  DSCR entries: {len(report.get('dscr', []))}")
        print(f"  Reserve entries: {len(report.get('reserves', []))}")
        print(f"  PnL entries: {len(report.get('pnl', []))}")
        print(f"  Site entries: {len(report.get('sites', []))}")
        return

    # Generate Excel workbook
    output_dir = PROJECT_ROOT / "output" / "lender_reports"
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = f"lender_pack_{args.scope}_{period}_{date.today().isoformat()}.xlsx"
    output_path = output_dir / filename

    generate_excel(report, period, args.scope, output_path)
    print(f"[INFO] Excel workbook saved: {output_path}")

    # Generate executive narrative
    narrative = generate_narrative(report, period, args.scope)
    print(f"[INFO] Narrative generated ({len(narrative)} chars)")

    # Save narrative alongside the workbook
    narrative_path = output_dir / filename.replace(".xlsx", "_narrative.txt")
    narrative_path.write_text(narrative, encoding="utf-8")

    # Bank-grade PDF (Phase 9)
    pdf_path = output_dir / filename.replace(".xlsx", ".pdf")
    try:
        generate_pdf(report, narrative, period, args.scope, pdf_path)
        print(f"[INFO] PDF saved: {pdf_path}")
    except Exception as e:
        pdf_path = None
        print(f"[WARN] PDF generation failed: {e}")

    # Try to save via storage provider (GDrive in cloud, local root otherwise).
    # FileStore exposes write_bytes (not upload); it creates parent folders.
    # The DOWNLOAD is served from the file store (dashboard: load_report_pack):
    # this job's output/ directory is its own container's disk. Both rows
    # therefore record the STORE path. The PDF used to record the local path,
    # which no dashboard could ever read, and a failed upload was an [INFO]
    # line on a run that exited 0 with undownloadable packs.
    file_ref = str(output_path)
    pdf_ref = str(pdf_path) if pdf_path else None
    upload_error = None
    try:
        # The CONFIGURED store, the same one the dashboard reads from — never
        # the environment-dependent default (see get_configured_store).
        from core.providers.storage.factory import get_configured_store
        provider = get_configured_store()
        if provider:
            remote_path = f"lender_reports/{filename}"
            provider.write_bytes(remote_path, Path(output_path).read_bytes())
            file_ref = remote_path
            if pdf_path:
                remote_pdf = f"lender_reports/{Path(pdf_path).name}"
                provider.write_bytes(remote_pdf, Path(pdf_path).read_bytes())
                pdf_ref = remote_pdf
    except Exception as e:
        upload_error = f"{type(e).__name__}: {e}"
        print(f"[DEGRADED] pack NOT uploaded to the file store — it cannot be "
              f"downloaded from the dashboard: {upload_error}")

    # Record in report_packs (office_manager_db). ``project_co`` is NOT NULL
    # and names what the pack covers: the portfolio id when one was given,
    # otherwise the scope itself. Passing None for a whole-portfolio run (the
    # default, and what the scheduled/Launch run uses) crashed here AFTER the
    # Excel and PDF had been built and uploaded.
    pack_owner = pack_owner_label(args.portfolio, args.scope)
    with get_connection("office_manager") as conn:
        conn.execute(
            """INSERT INTO report_packs (project_co, pack_type, period, file_path, generated_by, notes)
               VALUES (?, ?, ?, ?, 'lender_packager', ?)""",
            (
                pack_owner,
                "lender_xlsx",
                period,
                file_ref,
                f"Excel + narrative | DSCR:{len(report.get('dscr',[]))} "
                f"Compliance:{len(report.get('dscr_compliance',[]))} "
                f"Guarantees:{len(report.get('guarantees',[]))}"
            )
        )
        if pdf_path:
            conn.execute(
                """INSERT INTO report_packs (project_co, pack_type, period, file_path, generated_by, notes)
                   VALUES (?, 'lender_pdf', ?, ?, 'lender_packager', ?)""",
                (pack_owner, period, pdf_ref,
                 "Bank PDF: narrative + DSCR covenant compliance + 12mo expected-vs-actual + guarantee status")
            )

    unavailable = report.get("unavailable", {})
    for section, why in unavailable.items():
        print(f"[DEGRADED] section {section!r} UNAVAILABLE in the pack: {why}")
    if unavailable or upload_error:
        print("Exit codes: 0 = complete, 2 = pack generated but a section is "
              "UNAVAILABLE (review above), 1 = crashed.")
    print(f"[OK] Generated {args.scope} report pack for {period}")
    print("=== Lender Packager Complete ===")
    return 2 if (unavailable or upload_error) else 0


if __name__ == "__main__":
    # main() returns 1 when the requested portfolio matches no LLCs. Calling it
    # bare discarded that, so the run exited 0 and an empty package looked fine.
    sys.exit(main() or 0)