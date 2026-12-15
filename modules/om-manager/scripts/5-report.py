"""
5_report.py -- Weekly O&M report generator (Excel + Gmail).

Reads om.db, aggregates invoice/incident data by LLC and vendor,
and generates a 6-tab Excel workbook with visual formatting.

Tabs:
  1. Invoice Detail         -- Raw invoice line items
  2. Annual by Project      -- Invoice totals by year/LLC
  3. Annual by Type         -- Invoice totals by year/type
  4. Portfolio Dashboard   -- Summary KPIs for each LLC
  5. Cost-per-kW-Year       -- $/kW-yr trend over years
  6. Active Incidents       -- Current open incidents
  7. Needs Review          -- Invoices the scanner could not resolve

Usage:
  python scripts\\5_report.py                      # Build Excel + send email
  python scripts\\5_report.py --dry-run            # Build Excel only (implies --no-email)
  python scripts\\5_report.py --send                # Force-send email (even in test mode)
  python scripts\\5_report.py --output custom.xlsx # Custom output path
"""

import sys
import os
import json
import argparse
from datetime import date, timedelta
from collections import defaultdict

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))
sys.path.insert(0, PROJECT_ROOT)

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

# Load business config
from core.config_loader import get_config, module_config_path
from core.email_subject import internal_subject
from core.portfolio import for_shared_audience
CONFIG = get_config()
FROM_EMAIL = CONFIG.admin_email
COMPANY_NAME = CONFIG.company_name
ADMIN_NAME = CONFIG.admin_name
COMPANY_ADDRESS = CONFIG.company_address

from db.connection import get_connection

# ==============================================================================
# Excel formatting constants
# ==============================================================================

FILL_NONE     = PatternFill(fill_type=None)
FILL_HEADER_DARK = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
FILL_HEADER_MED  = PatternFill(start_color="5B9BD5", end_color="5B9BD5", fill_type="solid")
FILL_GRAND_TOTAL = PatternFill(start_color="FFD966", end_color="FFD966", fill_type="solid")
FILL_HP          = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
FILL_BATCH       = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
FILL_OK          = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
FILL_GREY        = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
FILL_GREEN       = PatternFill(start_color="C6E0B4", end_color="C6E0B4", fill_type="solid")
FILL_YELLOW      = PatternFill(start_color="FFE699", end_color="FFE699", fill_type="solid")
FILL_RED         = PatternFill(start_color="FFCCCC", end_color="FFCCCC", fill_type="solid")

FONT_NORMAL     = Font(name="Calibri", size=10, color="000000")
FONT_WHITE_BOLD = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
FONT_TOTAL_BOLD = Font(name="Calibri", size=11, bold=True, color="000000")
FONT_TITLE      = Font(name="Calibri", size=16, bold=True, color="4472C4")
FONT_SUBTITLE   = Font(name="Calibri", size=11, bold=False, color="666666")

BORDER_THIN = Border(
    left=Side(style='thin'), right=Side(style='thin'),
    top=Side(style='thin'), bottom=Side(style='thin')
)

FMT_CURRENCY   = '"$"#,##0.00'
FMT_CURRENCY0  = '"$"#,##0'
FMT_DECIMAL2   = '#,##0.00'
FMT_COMMA      = '#,##0'
FMT_DATE       = 'YYYY-MM-DD'
FMT_PERCENT    = '0.0%'

# ==============================================================================
# DB helpers
# ==============================================================================

def open_db():
    return get_connection("om")

# ==============================================================================
# Data fetchers
# ==============================================================================

# The workbook is mailed to the shared operations group, so every fetch leaves
# out a RESTRICTED portfolio's entities (core.portfolio.for_shared_audience).

def fetch_invoices(conn):
    return for_shared_audience(conn.execute("""
        SELECT i.*,
               s.system_kw_dc, s.ppa_rate_per_kwh
        FROM invoice_history i
        LEFT JOIN site_registry s ON s.project_co = i.project_co
        WHERE COALESCE(i.status, 'active') = 'active'
        ORDER BY i.invoice_date DESC
    """).fetchall())

def fetch_site_registry(conn):
    return for_shared_audience(conn.execute("""
        SELECT * FROM site_registry
        ORDER BY project_co
    """).fetchall())

def fetch_open_invoice_issues(conn):
    """The invoice scanner's review queue (invoice_issues, status='open').

    Returns (rows, error). A missing table (migration 0026 not applied) is an
    error string, not an empty queue: "nothing to review" and "could not look"
    are different statements.
    """
    try:
        rows = conn.execute("""
            SELECT vendor_name, project_co, invoice_date, amount_usd, cost_type,
                   issue_types, action, filename, first_seen
            FROM invoice_issues WHERE status = 'open'
            ORDER BY first_seen
        """).fetchall()
        return for_shared_audience(rows), None
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        return [], f"{type(exc).__name__}: {exc}"

def fetch_incidents(conn):
    return for_shared_audience(conn.execute("""
        SELECT it.*,
               s.project_co,
               v.company_name AS vendor_name
        FROM incident_tracker it
        LEFT JOIN site_registry s ON s.site_id = it.site_id
        LEFT JOIN vendor_contacts v ON v.vendor_id = it.vendor_id
        WHERE it.status != 'CLOSED'
        ORDER BY it.detected_at DESC
    """).fetchall())

# ==============================================================================
# Helper functions
# ==============================================================================

def years_in_invoices(invoices):
    """Return sorted list of years present in invoices."""
    years = set()
    for inv in invoices:
        if inv["invoice_date"]:
            try:
                years.add(date.fromisoformat(str(inv["invoice_date"])[:10]).year)
            except Exception:
                pass
    return sorted(years)

def annual_by_project(invoices):
    """Dict: {project_co: {year: total_usd}}"""
    by_prj = defaultdict(lambda: defaultdict(float))
    for inv in invoices:
        if inv["project_co"] and inv["invoice_date"]:
            try:
                yr = date.fromisoformat(str(inv["invoice_date"])[:10]).year
                by_prj[inv["project_co"]][yr] += (inv["amount_usd"] or 0)
            except Exception:
                pass
    return by_prj

def ttm_cutoff(today=None):
    """Start of the trailing-twelve-month window: exactly 365 days back.

    "TTM" used to be everything since 1 January of LAST year, i.e. 12 to 24
    months depending on the date, which overstated $/kW-yr most in the spring.
    """
    return (today or date.today()) - timedelta(days=365)

def in_ttm(inv_date, today=None):
    return ttm_cutoff(today) < inv_date <= (today or date.today())

def ttm_total(invoices, project_co, today=None):
    """Twelve trailing months total for LLC."""
    total = 0.0
    for inv in invoices:
        if inv["project_co"] == project_co and inv["invoice_date"]:
            try:
                inv_date = date.fromisoformat(str(inv["invoice_date"])[:10])
                if in_ttm(inv_date, today):
                    total += (inv["amount_usd"] or 0)
            except Exception:
                pass
    return total

UNMAPPED_LABEL = "Unmapped (no registry site)"

def unmapped_project_cos(invoices, sites):
    """project_co values that carry cost but are not a site_registry row."""
    known = {s["project_co"] for s in sites}
    return sorted({inv["project_co"] for inv in invoices
                   if inv["project_co"] and inv["project_co"] not in known})

def kw_fill(per_kw):
    """Return fill based on $/kW-yr benchmark."""
    if per_kw is None:
        return FILL_NONE
    if per_kw < 15:
        return FILL_GREEN
    if per_kw <= 30:
        return FILL_YELLOW
    return FILL_RED

# ==============================================================================
# Tab builders
# ==============================================================================

# Set by main() from --banner: staleness warnings printed on every sheet.
BANNERS = []

def write_title_block(ws, title, subtitle, run_date):
    """Write common title/subtitle/date block at top of sheet."""
    # Title
    ws.cell(row=1, column=1, value=title)
    ws.cell(row=1, column=1).font = FONT_TITLE

    # Subtitle
    ws.cell(row=2, column=1, value=subtitle)
    ws.cell(row=2, column=1).font = FONT_SUBTITLE

    # Run date
    ws.cell(row=3, column=1, value=f"Report date: {run_date.strftime('%B %d, %Y')}")
    ws.cell(row=3, column=1).font = Font(name="Calibri", size=9, color="666666")

    if BANNERS:
        ws.cell(row=4, column=1, value="WARNING: " + " | ".join(BANNERS))
        ws.cell(row=4, column=1).font = Font(name="Calibri", size=10, bold=True, color="9C0006")

    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 18

# ==============================================================================
# TAB 1 -- Invoice Detail
# ==============================================================================

def build_tab_invoice_detail(wb, invoices, run_date):
    ws = wb.create_sheet("Invoice Detail")
    ws.freeze_panes = "A6"

    write_title_block(
        ws,
        f"{COMPANY_NAME} -- Invoice Detail",
        "Raw invoice line items from vendor invoices",
        run_date,
    )

    # Headers row 5
    COLS = [
        ("Invoice #",  15),
        ("Date",        12),
        ("Vendor",      22),
        ("LLC",         22),
        ("Site",        26),
        ("Inverter",    22),
        ("Type",        16),
        ("Description", 40),
        ("Amount ($)",  14),
    ]

    for ci, (lbl, width) in enumerate(COLS, 1):
        c = ws.cell(row=5, column=ci, value=lbl)
        c.fill = FILL_HEADER_DARK; c.font = FONT_WHITE_BOLD
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = BORDER_THIN
        ws.column_dimensions[get_column_letter(ci)].width = width
    ws.row_dimensions[5].height = 20

    # Data rows
    row = 6
    for inv in invoices:
        vals = [
            (inv["invoice_num"] or "",                   None, "left"),
            (str(inv["invoice_date"])[:10] if inv["invoice_date"] else "", FMT_DATE, "center"),
            (inv["vendor_name"] or "",                    None, "left"),
            (inv["project_co"] or "",                      None, "left"),
            (inv.get("project_short") or "",             None, "left"),
            ("",                                         None, "left"),
            (inv["cost_type"] or "",                     None, "left"),
            (inv["notes"] or "",                         None, "left"),
            (inv["amount_usd"],                          FMT_CURRENCY, "right"),
        ]

        for ci, (val, fmt, align) in enumerate(vals, 1):
            c = ws.cell(row=row, column=ci, value=val)
            c.font = FONT_NORMAL
            c.alignment = Alignment(horizontal=align, vertical="center")
            c.border = BORDER_THIN
            if fmt:
                c.number_format = fmt

        row += 1

# ==============================================================================
# TAB 2 -- Annual by Project
# ==============================================================================

def build_tab_annual_by_project(wb, invoices, sites, run_date):
    ws = wb.create_sheet("Annual by Project")
    ws.freeze_panes = "B7"

    write_title_block(
        ws,
        f"{COMPANY_NAME} -- Annual Invoice Totals by Project (LLC)",
        "Invoice totals by year for each LLC",
        run_date,
    )

    years  = years_in_invoices(invoices)
    by_prj = annual_by_project(invoices)
    site_kw = {s["project_co"]: (s["system_kw_dc"] or 0.0) for s in sites}

    # Headers row 6
    ws.cell(row=6, column=1, value="Project (LLC)")
    ws.cell(row=6, column=1).fill = FILL_HEADER_DARK
    ws.cell(row=6, column=1).font = FONT_WHITE_BOLD
    ws.cell(row=6, column=1).alignment = Alignment(horizontal="center", vertical="center")
    ws.cell(row=6, column=1).border = BORDER_THIN
    ws.column_dimensions["A"].width = 30

    for yr_i, yr in enumerate(years):
        col = 2 + yr_i
        c = ws.cell(row=6, column=col, value=str(yr))
        c.fill = FILL_HEADER_DARK; c.font = FONT_WHITE_BOLD
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = BORDER_THIN
        ws.column_dimensions[get_column_letter(col)].width = 16

    # TTM column
    ttm_col = 2 + len(years)
    c = ws.cell(row=6, column=ttm_col, value="TTM")
    c.fill = FILL_HEADER_MED; c.font = FONT_WHITE_BOLD
    c.alignment = Alignment(horizontal="center", vertical="center")
    c.border = BORDER_THIN
    ws.column_dimensions[get_column_letter(ttm_col)].width = 16

    ws.row_dimensions[6].height = 20

    # Data rows
    row = 7
    yr_totals   = defaultdict(float)
    grand_ttm   = 0.0

    for si, site in enumerate(sorted(sites, key=lambda s: s["project_co"])):
        name = site["project_co"]
        c = ws.cell(row=row, column=1, value=name)
        c.font = FONT_NORMAL; c.border = BORDER_THIN
        c.alignment = Alignment(vertical="center")

        for yr_i, yr in enumerate(years):
            col = 2 + yr_i
            val = by_prj[name].get(yr, 0.0)
            c = ws.cell(row=row, column=col, value=val)
            c.number_format = FMT_CURRENCY0
            c.alignment = Alignment(horizontal="right", vertical="center")
            c.border = BORDER_THIN
            yr_totals[yr] += val

        # TTM
        ttm = ttm_total(invoices, name)
        c = ws.cell(row=row, column=ttm_col, value=ttm)
        c.number_format = FMT_CURRENCY0
        c.alignment = Alignment(horizontal="right", vertical="center")
        c.border = BORDER_THIN
        grand_ttm += ttm

        row += 1

    # Costs booked to a project_co that is not a registry site used to vanish
    # from this tab while tab 3 (by type) counted them, so the tabs disagreed.
    unmapped = unmapped_project_cos(invoices, sites)
    if unmapped:
        c = ws.cell(row=row, column=1, value=UNMAPPED_LABEL)
        c.font = Font(name="Calibri", size=10, italic=True); c.border = BORDER_THIN
        for yr_i, yr in enumerate(years):
            col = 2 + yr_i
            val = sum(by_prj[u].get(yr, 0.0) for u in unmapped)
            c = ws.cell(row=row, column=col, value=val)
            c.number_format = FMT_CURRENCY0
            c.alignment = Alignment(horizontal="right", vertical="center")
            c.border = BORDER_THIN
            yr_totals[yr] += val
        ttm = sum(ttm_total(invoices, u) for u in unmapped)
        c = ws.cell(row=row, column=ttm_col, value=ttm)
        c.number_format = FMT_CURRENCY0
        c.alignment = Alignment(horizontal="right", vertical="center")
        c.border = BORDER_THIN
        grand_ttm += ttm
        row += 1

    # Total row
    c = ws.cell(row=row, column=1, value="TOTAL")
    c.fill = FILL_GRAND_TOTAL; c.font = FONT_TOTAL_BOLD; c.border = BORDER_THIN

    for yr_i, yr in enumerate(years):
        col = 2 + yr_i
        val = yr_totals[yr]
        c = ws.cell(row=row, column=col, value=val)
        c.fill = FILL_GRAND_TOTAL; c.font = FONT_TOTAL_BOLD
        c.number_format = FMT_CURRENCY0
        c.alignment = Alignment(horizontal="right"); c.border = BORDER_THIN

    c = ws.cell(row=row, column=ttm_col, value=grand_ttm)
    c.fill = FILL_GRAND_TOTAL; c.font = FONT_TOTAL_BOLD
    c.number_format = FMT_CURRENCY0
    c.alignment = Alignment(horizontal="right"); c.border = BORDER_THIN

# ==============================================================================
# TAB 3 -- Annual by Type
# ==============================================================================

def build_tab_annual_by_type(wb, invoices, config, run_date):
    ws = wb.create_sheet("Annual by Type")
    ws.freeze_panes = "B7"

    write_title_block(
        ws,
        f"{COMPANY_NAME} -- Annual Invoice Totals by Type",
        "Invoice totals by year and type",
        run_date,
    )

    years = years_in_invoices(invoices)

    # Group by type
    by_type = defaultdict(lambda: defaultdict(float))
    for inv in invoices:
        if inv["cost_type"] and inv["invoice_date"]:
            try:
                yr = date.fromisoformat(str(inv["invoice_date"])[:10]).year
                by_type[inv["cost_type"]][yr] += (inv["amount_usd"] or 0)
            except Exception:
                pass

    # Headers row 6
    ws.cell(row=6, column=1, value="Invoice Type")
    ws.cell(row=6, column=1).fill = FILL_HEADER_DARK
    ws.cell(row=6, column=1).font = FONT_WHITE_BOLD
    ws.cell(row=6, column=1).alignment = Alignment(horizontal="center", vertical="center")
    ws.cell(row=6, column=1).border = BORDER_THIN
    ws.column_dimensions["A"].width = 30

    for yr_i, yr in enumerate(years):
        col = 2 + yr_i
        c = ws.cell(row=6, column=col, value=str(yr))
        c.fill = FILL_HEADER_DARK; c.font = FONT_WHITE_BOLD
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = BORDER_THIN
        ws.column_dimensions[get_column_letter(col)].width = 16

    ws.row_dimensions[6].height = 20

    # Data rows
    row = 7
    yr_totals = defaultdict(float)
    types_sorted = sorted(by_type.keys())

    for itype in types_sorted:
        c = ws.cell(row=row, column=1, value=itype)
        c.font = FONT_NORMAL; c.border = BORDER_THIN
        c.alignment = Alignment(vertical="center")

        for yr_i, yr in enumerate(years):
            col = 2 + yr_i
            val = by_type[itype].get(yr, 0.0)
            c = ws.cell(row=row, column=col, value=val)
            c.number_format = FMT_CURRENCY0
            c.alignment = Alignment(horizontal="right", vertical="center")
            c.border = BORDER_THIN
            yr_totals[yr] += val

        row += 1

    # Total row
    c = ws.cell(row=row, column=1, value="TOTAL")
    c.fill = FILL_GRAND_TOTAL; c.font = FONT_TOTAL_BOLD; c.border = BORDER_THIN

    for yr_i, yr in enumerate(years):
        col = 2 + yr_i
        val = yr_totals[yr]
        c = ws.cell(row=row, column=col, value=val)
        c.fill = FILL_GRAND_TOTAL; c.font = FONT_TOTAL_BOLD
        c.number_format = FMT_CURRENCY0
        c.alignment = Alignment(horizontal="right"); c.border = BORDER_THIN

# ==============================================================================
# TAB 4 -- Portfolio Dashboard
# ==============================================================================

def build_tab_portfolio_dashboard(wb, invoices, sites, incidents, config, run_date):
    ws = wb.create_sheet("Portfolio Dashboard")
    ws.freeze_panes = "B7"

    write_title_block(
        ws,
        f"{COMPANY_NAME} -- Portfolio Dashboard",
        "KPIs for each LLC",
        run_date,
    )

    # Headers row 6
    COLS = [
        ("LLC", 26),
        ("System Size (kW-DC)", 20),
        ("Total Invoices", 16),
        ("Lifetime Cost ($)", 18),
        ("Lifetime $/kW", 16),
        ("TTM Cost ($)", 16),
        ("TTM $/kW", 14),
        ("Open Incidents", 16),
        ("HP Incidents", 14),
        ("Batch Incidents", 16),
    ]

    for ci, (lbl, width) in enumerate(COLS, 1):
        c = ws.cell(row=6, column=ci, value=lbl)
        c.fill = FILL_HEADER_DARK; c.font = FONT_WHITE_BOLD
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = BORDER_THIN
        ws.column_dimensions[get_column_letter(ci)].width = width
    ws.row_dimensions[6].height = 20

    # Aggregate data by LLC
    llc_data = defaultdict(lambda: {
        "kw_dc": 0.0,
        "lifetime_cost": 0.0,
        "ttm_cost": 0.0,
        "open_incidents": 0,
        "hp_incidents": 0,
        "batch_incidents": 0,
    })

    for site in sites:
        llc = site["project_co"] or "Unknown"
        llc_data[llc]["kw_dc"] += (site["system_kw_dc"] or 0.0)

    for inv in invoices:
        llc = inv["project_co"] or "Unknown"
        amt = inv["amount_usd"] or 0
        llc_data[llc]["lifetime_cost"] += amt

        # TTM check
        if inv["invoice_date"]:
            try:
                inv_date = date.fromisoformat(str(inv["invoice_date"])[:10])
                if in_ttm(inv_date):
                    llc_data[llc]["ttm_cost"] += amt
            except Exception:
                pass

    for inc in incidents:
        llc = inc["project_co"] or "Unknown"
        llc_data[llc]["open_incidents"] += 1
        if inc["priority"] == "HIGH_PRIORITY":
            llc_data[llc]["hp_incidents"] += 1
        if "BATCH" in (inc["status"] or ""):
            llc_data[llc]["batch_incidents"] += 1

    # Data rows
    row = 7
    port_kw   = 0.0
    port_lt   = 0.0
    port_ttm  = 0.0
    port_open = 0
    port_hp   = 0
    port_bt   = 0

    sorted_llcs = sorted(llc_data.keys())
    for llc in sorted_llcs:
        d = llc_data[llc]
        kw   = d["kw_dc"]
        lt   = d["lifetime_cost"]
        ttm  = d["ttm_cost"]
        lt_kw = (lt / kw) if kw > 0 else None
        ttm_kw = (ttm / kw) if kw > 0 else None

        vals = [
            (llc,                    None,          "left"),
            (kw,                     FMT_COMMA,     "right"),
            (sum(1 for i in invoices if i["project_co"] == llc), FMT_COMMA, "center"),
            (lt,                     FMT_CURRENCY0, "right"),
            (lt_kw,                  FMT_DECIMAL2,  "right"),
            (ttm,                    FMT_CURRENCY0, "right"),
            (ttm_kw,                 FMT_DECIMAL2,  "right"),
            (d["open_incidents"],   FMT_COMMA,     "center"),
            (d["hp_incidents"],     FMT_COMMA,     "center"),
            (d["batch_incidents"],  FMT_COMMA,     "center"),
        ]

        for ci, (val, fmt, align) in enumerate(vals, 1):
            c = ws.cell(row=row, column=ci, value=val)
            c.font = FONT_NORMAL
            c.alignment = Alignment(horizontal=align, vertical="center")
            c.border = BORDER_THIN
            if fmt:
                c.number_format = fmt

        port_kw   += d.get("kw_dc", 0) or 0
        port_lt   += d.get("lifetime_cost", 0) or 0
        port_ttm  += d.get("ttm_cost", 0) or 0
        port_open += d.get("open_incidents", 0) or 0
        port_hp   += d.get("hp_incidents", 0) or 0
        port_bt   += d.get("batch_incidents", 0) or 0
        row += 1

    # Portfolio total row
    port_lt_kw  = (port_lt / port_kw)  if port_kw > 0 else None
    port_ttm_kw = (port_ttm / port_kw) if port_kw > 0 else None

    totals = [
        ("PORTFOLIO TOTAL",  None,    "left"),
        (port_kw,           FMT_COMMA, "right"),
        (None,              None,    "right"),
        (port_lt,           FMT_CURRENCY0, "right"),
        (port_lt_kw,        FMT_DECIMAL2,  "right"),
        (port_ttm,          FMT_CURRENCY0, "right"),
        (port_ttm_kw,       FMT_DECIMAL2,  "right"),
        (int(port_open),    FMT_COMMA,    "center"),
        (int(port_hp),      FMT_COMMA,    "center"),
        (int(port_bt),      FMT_COMMA,    "center"),
    ]

    for ci, (val, fmt, align) in enumerate(totals, 1):
        c = ws.cell(row=row, column=ci, value=val)
        c.fill = FILL_GRAND_TOTAL; c.font = FONT_TOTAL_BOLD
        c.alignment = Alignment(horizontal=align, vertical="center")
        c.border = BORDER_THIN
        if fmt:
            c.number_format = fmt

    row += 2
    _write_kw_legend(ws, row, 1)

def _write_kw_legend(ws, row, col):
    ws.cell(row=row, column=col, value="$/kW-Year colour guide:")
    ws.cell(row=row, column=col).font = Font(name="Calibri", size=9, bold=True)
    items = [
        (FILL_GREEN,  "< $15 / kW-yr  -- Below benchmark"),
        (FILL_YELLOW, "$15-$30 / kW-yr -- Typical range"),
        (FILL_RED,    "> $30 / kW-yr  -- Above benchmark, review costs"),
    ]
    for i, (fill, label) in enumerate(items):
        c = ws.cell(row=row+i+1, column=col, value=f"  {label}")
        c.fill = fill; c.font = Font(name="Calibri", size=9)

# ==============================================================================
# TAB 5 -- $/kW-Year Trend
# ==============================================================================

def build_tab_kw_trend(wb, invoices, sites, run_date):
    ws = wb.create_sheet("Cost-per-kW-Year")
    ws.freeze_panes = "B7"

    write_title_block(
        ws,
        f"{COMPANY_NAME} -- O&M $/kW-Year Trend",
        "Annual cost efficiency per LLC -- green < $15, yellow $15-$30, red > $30",
        run_date,
    )

    years  = years_in_invoices(invoices)
    by_prj = annual_by_project(invoices)
    site_kw = {s["project_co"]: (s["system_kw_dc"] or 0.0) for s in sites}
    sorted_sites = sorted(sites, key=lambda s: s["project_co"])

    # Headers row 6
    ws.cell(row=6, column=1, value="Project (LLC)").fill = FILL_HEADER_DARK
    ws.cell(row=6, column=1).font = FONT_WHITE_BOLD
    ws.cell(row=6, column=1).alignment = Alignment(horizontal="center", vertical="center")
    ws.cell(row=6, column=1).border = BORDER_THIN
    ws.column_dimensions["A"].width = 30

    for yr_i, yr in enumerate(years):
        col = 2 + yr_i
        c = ws.cell(row=6, column=col, value=str(yr))
        c.fill = FILL_HEADER_DARK; c.font = FONT_WHITE_BOLD
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = BORDER_THIN
        ws.column_dimensions[get_column_letter(col)].width = 13

    # TTM column
    ttm_col = 2 + len(years)
    c = ws.cell(row=6, column=ttm_col, value="TTM")
    c.fill = FILL_HEADER_MED; c.font = FONT_WHITE_BOLD
    c.alignment = Alignment(horizontal="center", vertical="center")
    c.border = BORDER_THIN
    ws.column_dimensions[get_column_letter(ttm_col)].width = 13

    ws.row_dimensions[6].height = 20

    row = 7
    yr_totals   = defaultdict(float)
    yr_kw_totals = defaultdict(float)
    grand_kw    = 0.0
    ttm_tot_usd = 0.0
    ttm_tot_kw  = 0.0

    for si, site in enumerate(sorted_sites):
        name  = site["project_co"]
        kw_dc = site["system_kw_dc"] or 0.0

        c = ws.cell(row=row, column=1, value=name)
        c.font = FONT_NORMAL; c.border = BORDER_THIN
        c.alignment = Alignment(vertical="center")

        for yr_i, yr in enumerate(years):
            col    = 2 + yr_i
            yr_usd = by_prj[name].get(yr, 0.0)
            per_kw = (yr_usd / kw_dc) if kw_dc > 0 and yr_usd > 0 else None

            cell = ws.cell(row=row, column=col, value=per_kw)
            cell.fill = kw_fill(per_kw) if per_kw else FILL_NONE
            cell.number_format = FMT_DECIMAL2
            cell.alignment = Alignment(horizontal="right", vertical="center")
            cell.border = BORDER_THIN
            if per_kw is not None:
                cell.font = Font(name="Calibri", size=10, bold=(per_kw > 30))
            else:
                cell.font = FONT_NORMAL

            yr_totals[yr]    += yr_usd
            yr_kw_totals[yr] += kw_dc

        # TTM
        ttm_usd = ttm_total(invoices, name)
        ttm_kw  = (ttm_usd / kw_dc) if kw_dc > 0 and ttm_usd > 0 else None
        cell = ws.cell(row=row, column=ttm_col, value=ttm_kw)
        cell.fill = kw_fill(ttm_kw) if ttm_kw else FILL_NONE
        cell.number_format = FMT_DECIMAL2
        cell.alignment = Alignment(horizontal="right", vertical="center")
        cell.border = BORDER_THIN
        cell.font = Font(name="Calibri", size=10, bold=(ttm_kw or 0) > 30)

        grand_kw    += kw_dc
        ttm_tot_usd += ttm_usd
        row += 1

    # Portfolio weighted average row
    c = ws.cell(row=row, column=1, value="PORTFOLIO WEIGHTED AVG")
    c.fill = FILL_GRAND_TOTAL; c.font = FONT_TOTAL_BOLD; c.border = BORDER_THIN

    for yr_i, yr in enumerate(years):
        col    = 2 + yr_i
        wt_avg = (yr_totals[yr] / yr_kw_totals[yr]) if yr_kw_totals[yr] > 0 else None
        cell   = ws.cell(row=row, column=col, value=wt_avg)
        cell.fill = FILL_GRAND_TOTAL; cell.font = FONT_TOTAL_BOLD
        cell.number_format = FMT_DECIMAL2
        cell.alignment = Alignment(horizontal="right"); cell.border = BORDER_THIN

    ttm_avg = (ttm_tot_usd / grand_kw) if grand_kw > 0 else None
    cell = ws.cell(row=row, column=ttm_col, value=ttm_avg)
    cell.fill = FILL_GRAND_TOTAL; cell.font = FONT_TOTAL_BOLD
    cell.number_format = FMT_DECIMAL2
    cell.alignment = Alignment(horizontal="right"); cell.border = BORDER_THIN

    unmapped = unmapped_project_cos(invoices, sites)
    if unmapped:
        un_total = sum(sum(by_prj[u].values()) for u in unmapped)
        row += 1
        ws.cell(row=row, column=1,
                value=(f"Note: ${un_total:,.0f} of cost is booked to project_co values with "
                       f"no registry site / kW ({len(unmapped)}) and is excluded from $/kW. "
                       f"See 'Annual by Project' > {UNMAPPED_LABEL}.")
                ).font = Font(name="Calibri", size=9, italic=True, color="9C0006")

    row += 2
    _write_kw_legend(ws, row, 1)

# ==============================================================================
# TAB 6 -- Active Incidents
# ==============================================================================

def build_tab_active_incidents(wb, incidents, run_date):
    ws = wb.create_sheet("Active Incidents")
    ws.freeze_panes = "A6"

    write_title_block(
        ws,
        f"{COMPANY_NAME} -- Active O&M Incidents",
        f"Live snapshot -- all non-CLOSED incidents as of {run_date.strftime('%B %d, %Y')}",
        run_date,
    )

    COLS = [
        ("Priority",       12),
        ("Status",         18),
        ("LLC",            26),
        ("Site",           26),
        ("Device",         18),
        ("Fault Type",     16),
        ("Detected",       13),
        ("Days Open",      10),
        ("Vendor",         18),
        ("Quote ($)",      13),
        ("Revenue @ Risk (7d)", 15),
        ("Notes",          35),
    ]

    for ci, (lbl, width) in enumerate(COLS, 1):
        c = ws.cell(row=5, column=ci, value=lbl)
        c.fill = FILL_HEADER_DARK; c.font = FONT_WHITE_BOLD
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = BORDER_THIN
        ws.column_dimensions[get_column_letter(ci)].width = width
    ws.row_dimensions[5].height = 22

    today = date.today()
    row = 6

    for inc in incidents:
        # Row fill by status/priority
        priority = inc["priority"] or ""
        status   = inc["status"]   or ""

        if priority == "HIGH_PRIORITY":
            rfill = FILL_HP
        elif "BATCH" in status or "BATCH" in priority:
            rfill = FILL_BATCH
        elif status == "PENDING_CLOSEOUT":
            rfill = FILL_OK
        else:
            rfill = FILL_GREY

        # Days open
        try:
            detected = date.fromisoformat(str(inc["detected_at"])[:10])
            days_open = (today - detected).days
        except Exception:
            detected  = None
            days_open = None

        vals = [
            (priority,                   None,          "center"),
            (status,                     None,          "center"),
            (inc["project_co"] or "",      None,          "left"),
            (inc["ae_site_name"] or "",  None,          "left"),
            (inc["ae_inverter_name"] or "", None,        "left"),
            (inc["fault_type"] or "",    None,          "center"),
            (str(inc["detected_at"])[:10] if inc["detected_at"] else "", None, "center"),
            (days_open,                  FMT_COMMA,     "center"),
            (inc.get("vendor_name") or "", None, "left"),
            (inc.get("quote_amount_usd"),    FMT_CURRENCY,  "right"),
            (inc.get("revenue_at_risk_7day_usd"), FMT_CURRENCY,  "right"),
            (inc["notes"] or "",         None,          "left"),
        ]

        for ci, (val, fmt, align) in enumerate(vals, 1):
            c = ws.cell(row=row, column=ci, value=val)
            c.fill = rfill; c.font = FONT_NORMAL
            c.alignment = Alignment(horizontal=align, vertical="center", wrap_text=(ci == 12))
            c.border = BORDER_THIN
            if fmt:
                c.number_format = fmt

        # Bold the priority cell
        ws.cell(row=row, column=1).font = Font(
            name="Calibri", size=10, bold=True,
            color=("9C0006" if priority == "HIGH_PRIORITY" else "7D6608"),
        )

        # Days-open colour: red if > 14
        if days_open and days_open > 14:
            ws.cell(row=row, column=8).fill = FILL_RED
            ws.cell(row=row, column=8).font = Font(name="Calibri", size=10, bold=True, color="9C0006")

        row += 1

    if row == 6:
        # No incidents
        c = ws.cell(row=6, column=1, value="[OK]  No active incidents.")
        c.font = Font(name="Calibri", size=11, bold=True, color="375623")
        c.fill = FILL_GREEN

    # Summary counts at bottom
    row += 1
    hp_count    = sum(1 for i in incidents if i["priority"] == "HIGH_PRIORITY")
    batch_count = sum(1 for i in incidents if "BATCH" in (i["status"] or ""))
    total_count = len(incidents)

    ws.cell(row=row, column=1, value=f"Total open: {total_count}  |  HIGH PRIORITY: {hp_count}  |  BATCH: {batch_count}")
    ws.cell(row=row, column=1).font = Font(name="Calibri", size=9, bold=True, color="444444")

# ==============================================================================
# TAB 7 -- Needs Review (invoice scanner issues)
# ==============================================================================

def build_tab_needs_review(wb, issues, error, run_date):
    ws = wb.create_sheet("Needs Review")
    ws.freeze_panes = "A6"

    write_title_block(
        ws,
        f"{COMPANY_NAME} -- Invoices Needing Review",
        "Invoices the scanner could not classify, price or de-duplicate on its own",
        run_date,
    )
    COLS = [("Vendor", 24), ("LLC", 26), ("Invoice Date", 13), ("Amount ($)", 13),
            ("Cost Type", 22), ("Issue", 28), ("What to do", 50), ("File", 34),
            ("First seen", 13)]
    for ci, (lbl, width) in enumerate(COLS, 1):
        c = ws.cell(row=5, column=ci, value=lbl)
        c.fill = FILL_HEADER_DARK; c.font = FONT_WHITE_BOLD
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = BORDER_THIN
        ws.column_dimensions[get_column_letter(ci)].width = width

    if error:
        c = ws.cell(row=6, column=1, value=f"[!] Review queue could not be read: {error}")
        c.font = Font(name="Calibri", size=11, bold=True, color="9C0006"); c.fill = FILL_RED
        return
    row = 6
    for it in issues:
        vals = [it["vendor_name"] or "", it["project_co"] or "",
                str(it["invoice_date"] or "")[:10], it["amount_usd"],
                it["cost_type"] or "", it["issue_types"] or "", it["action"] or "",
                it["filename"] or "", str(it["first_seen"] or "")[:10]]
        for ci, val in enumerate(vals, 1):
            c = ws.cell(row=row, column=ci, value=val)
            c.font = FONT_NORMAL; c.border = BORDER_THIN
            c.fill = FILL_YELLOW if ci == 6 else FILL_NONE
            if ci == 4:
                c.number_format = FMT_CURRENCY
        row += 1
    if row == 6:
        c = ws.cell(row=6, column=1, value="[OK]  Nothing needs review.")
        c.font = Font(name="Calibri", size=11, bold=True, color="375623"); c.fill = FILL_GREEN

# ==============================================================================
# Gmail helpers
# ==============================================================================

def get_gmail_service(config):
    """Mail provider for the weekly report (backlog W9.4).

    get_mail_provider honours the tenant.json backend switch; purpose="om"
    resolves the O&M mailbox. Token lookup mirrors the old get_email_client:
    token-om.json then credentials.json.
    """
    from core.providers.mail import get_mail_provider
    return get_mail_provider(purpose="om")

def _read_weekly_log(run_date) -> str:
    logs_dir = os.path.join(PROJECT_ROOT, "modules", "om-manager", "logs")
    log_path = os.path.join(logs_dir,
                            f"{run_date.isoformat()}_weekly_report.log")
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return "(log unavailable)"

def send_or_draft_report(gmail, config, excel_path, run_date, force_send, dry_run=False):
    from core.providers.mail.base import MailAttachment

    mode = config.get("mode", "test")
    to_email = config["email"].get("weekly_report_recipient") or getattr(CONFIG, "notification_email", None) or CONFIG.admin_email

    subject_prefix = "[TEST] " if mode == "test" else ""
    subject = internal_subject(
        f"{subject_prefix}O&M Weekly Report — {run_date.strftime('%B %d, %Y')}")

    banner_plain = "".join(f"WARNING: {b}\n" for b in BANNERS)
    banner_plain = banner_plain + "\n" if banner_plain else ""
    banner_html = "".join(
        f'<p style="color:#9C0006;font-weight:bold">WARNING: {b.replace("&", "&amp;").replace("<", "&lt;")}</p>'
        for b in BANNERS)

    plain_body = f"""{banner_plain}Hi {ADMIN_NAME},

Please find attached the weekly O&M report for {COMPANY_NAME}.

Report includes:
- Invoice details by project and type
- Annual cost trends
- Active incident summary

Let me know if you have any questions.

Best regards,
{COMPANY_NAME} O&M Manager
{COMPANY_ADDRESS}
"""

    log_text = _read_weekly_log(run_date)

    def _esc(s):
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    html_body = f"""\
<html><body style="font-family:-apple-system,Arial,sans-serif;color:#222;max-width:800px;margin:0 auto;padding:20px">
{banner_html}<p>Hi {ADMIN_NAME},</p>
<p>Please find attached the weekly O&M report for <strong>{COMPANY_NAME}</strong>.</p>
<p>Report includes:</p>
<ul>
  <li>Invoice details by project and type</li>
  <li>Annual cost trends</li>
  <li>Active incident summary</li>
</ul>
<p>Let me know if you have any questions.</p>
<p>Best regards,<br>{COMPANY_NAME} O&M Manager<br>{COMPANY_ADDRESS}</p>
<hr style="border:none;border-top:1px solid #ddd;margin:24px 0">
<h3 style="color:#444;margin-bottom:8px">Run Log</h3>
<pre style="background:#f4f4f4;padding:12px;border-radius:4px;font-size:11px;line-height:1.5;overflow-x:auto;white-space:pre-wrap">{_esc(log_text)}</pre>
</body></html>"""

    with open(excel_path, "rb") as f:
        file_data = f.read()
    attachment = MailAttachment(
        filename=os.path.basename(excel_path),
        content=file_data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    # send_message applies internal_subject() (idempotent) and carries the
    # HTML body structurally (W9.3). draft/create_draft never prefixes.
    if mode == "production" or force_send:
        sent_id = gmail.send_message(
            to=to_email,
            subject=subject,
            body=plain_body,
            html_body=html_body,
            attachments=[attachment],
            from_addr=FROM_EMAIL,
        )
        print(f"[EMAIL] SENT -> {to_email} | message_id={sent_id}")
    else:
        draft = gmail.create_draft(
            to=to_email,
            subject=subject,
            body=plain_body,
            html_body=html_body,
            attachments=[attachment],
            from_addr=FROM_EMAIL,
        )
        print(f"[EMAIL] DRAFT -> {to_email} | draft_id={draft.draft_id}")

# ==============================================================================
# Main report builder
# ==============================================================================

def build_report(conn, config, output_path, run_date):
    print(f"[REPORT] Building report -> {output_path}")

    invoices  = fetch_invoices(conn)
    sites     = fetch_site_registry(conn)
    incidents = fetch_incidents(conn)
    review_issues, review_error = fetch_open_invoice_issues(conn)

    print(f"  Invoices: {len(invoices)} | Sites: {len(sites)} | Open incidents: {len(incidents)}")

    wb = openpyxl.Workbook()
    # Remove default sheet
    wb.remove(wb.active)

    print("  Tab 1: Invoice Detail...")
    build_tab_invoice_detail(wb, invoices, run_date)

    print("  Tab 2: Annual by Project...")
    build_tab_annual_by_project(wb, invoices, sites, run_date)

    print("  Tab 3: Annual by Type...")
    build_tab_annual_by_type(wb, invoices, config, run_date)

    print("  Tab 4: Portfolio Dashboard...")
    build_tab_portfolio_dashboard(wb, invoices, sites, incidents, config, run_date)

    print("  Tab 5: $/kW-Year Trend...")
    build_tab_kw_trend(wb, invoices, sites, run_date)

    print("  Tab 6: Active Incidents...")
    build_tab_active_incidents(wb, incidents, run_date)

    print("  Tab 7: Needs Review...")
    build_tab_needs_review(wb, review_issues, review_error, run_date)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    wb.save(output_path)
    print(f"[REPORT] Saved -> {output_path}")
    return output_path

# ==============================================================================
# Entry point
# ==============================================================================

def main():
    parser = argparse.ArgumentParser(description="Generate weekly O&M Excel report and email it.")
    parser.add_argument("--dry-run",   action="store_true", help="Build Excel only; implies --no-email")
    parser.add_argument("--send",      action="store_true", help="Force-send email (even in test mode)")
    parser.add_argument("--no-email",  action="store_true", help="Skip email step")
    parser.add_argument("--output",    default=None,        help="Custom output path for Excel file")
    parser.add_argument("--banner",    action="append", default=[],
                        help="Warning line printed on every sheet and in the email (repeatable)")
    args = parser.parse_args()
    BANNERS[:] = args.banner
    if args.dry_run:
        args.no_email = True      # a dry run must never send or draft mail

    config_path = module_config_path("om-manager", "om-config.json")
    with open(config_path) as f:
        config = json.load(f)
    run_date = date.today()

    # Default output path
    if args.output:
        output_path = args.output
    else:
        reports_dir = os.path.join(PROJECT_ROOT, config["paths"].get("reports_dir", "reports"))
        os.makedirs(reports_dir, exist_ok=True)
        output_path = os.path.join(reports_dir, f"{run_date.isoformat()}_OM_Report.xlsx")

    # Open DB
    conn = open_db()

    try:
        build_report(conn, config, output_path, run_date)
    finally:
        conn.close()

    if not args.no_email:
        try:
            gmail = get_gmail_service(config)
            send_or_draft_report(gmail, config, output_path, run_date, args.send, dry_run=args.dry_run)
        except Exception as e:
            print(f"[ERROR] Gmail send/draft failed: {e}")
            print(f"  Report saved at: {output_path}")
            raise
    else:
        print("[NO-EMAIL] Report built. Email skipped." + (" (dry run)" if args.dry_run else ""))

if __name__ == "__main__":
    main()