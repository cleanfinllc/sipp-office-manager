"""
4_report.py — Generate Excel AR report from the database.

Output: reports/AR_Report_YYYY-MM-DD.xlsx

Tabs:
  Summary   — portfolio totals, open AR amount, collection rate, aging buckets
  Detail    — every invoice with match status, amount, payment date, delta
  Unmatched — invoices with no deposit found (action required)
  Partial   — amount-mismatched invoices (review needed)

Usage:
    python scripts\\4_report.py
    python scripts\\4_report.py --year 2026
    python scripts\\4_report.py --output reports\\AR_April_2026.xlsx
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import openpyxl
    from openpyxl.styles import (
        Font, PatternFill, Alignment, Border, Side, numbers  # noqa: F401 — availability probe
    )
    from openpyxl.utils import get_column_letter
except ImportError:
    print("ERROR: openpyxl not installed. Run: pip install openpyxl --break-system-packages")
    sys.exit(1)

SCRIPT_DIR = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
CONFIG_PATH = module_config_path("ar-checker", "ar-config.json")

# ---------------------------------------------------------------------------
# Load company profile for branding
# ---------------------------------------------------------------------------
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import get_config
_company = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))

MONTH_NAMES = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December",
}

# ---------------------------------------------------------------------------
# Style constants
# ---------------------------------------------------------------------------

GREEN_FILL  = PatternFill("solid", fgColor="C6EFCE")
YELLOW_FILL = PatternFill("solid", fgColor="FFEB9C")
RED_FILL    = PatternFill("solid", fgColor="FFC7CE")
BLUE_FILL   = PatternFill("solid", fgColor="BDD7EE")
GREY_FILL   = PatternFill("solid", fgColor="D9D9D9")
HEADER_FILL = PatternFill("solid", fgColor="1F4E79")

HEADER_FONT  = Font(bold=True, color="FFFFFF", name="Calibri", size=11)
BOLD_FONT    = Font(bold=True, name="Calibri", size=11)
NORMAL_FONT  = Font(name="Calibri", size=11)
TITLE_FONT   = Font(bold=True, name="Calibri", size=14)

THIN_BORDER = Border(
    left=Side(style="thin"), right=Side(style="thin"),
    top=Side(style="thin"), bottom=Side(style="thin"),
)

USD_FORMAT  = '#,##0.00'
PCT_FORMAT  = '0.0%'
DATE_FORMAT = 'YYYY-MM-DD'

def _h(ws, row: int, col: int, value, fill=None, font=None, number_format=None,
        alignment=None, border=None):
    """Write a cell with optional styling."""
    cell = ws.cell(row=row, column=col, value=value)
    if fill:
        cell.fill = fill
    if font:
        cell.font = font
    if number_format:
        cell.number_format = number_format
    if alignment:
        cell.alignment = alignment
    if border:
        cell.border = border
    return cell

def _header_row(ws, row: int, headers: list[str], start_col: int = 1):
    """Write a header row. start_col must line up with the block's data columns —
    the 'By LLC' and 'Aging' tables on the Summary tab live at column 4+, so a
    hardcoded column 1 wrote their headers on top of the portfolio summary."""
    for col, text in enumerate(headers, start_col):
        _h(ws, row, col, text, fill=HEADER_FILL, font=HEADER_FONT,
           alignment=Alignment(horizontal="center"),
           border=THIN_BORDER)

def _auto_width(ws, min_width=10, max_width=50):
    for col in ws.columns:
        length = min_width
        for cell in col:
            if cell.value:
                length = max(length, min(len(str(cell.value)) + 2, max_width))
        ws.column_dimensions[get_column_letter(col[0].column)].width = length

def _status_fill(status: str) -> PatternFill | None:
    return {
        "matched":   GREEN_FILL,
        "partial":   YELLOW_FILL,
        "unmatched": RED_FILL,
        "manual":    BLUE_FILL,
    }.get(status)

# ---------------------------------------------------------------------------
# Data fetch
# ---------------------------------------------------------------------------

# An invoice is settled when a deposit has been applied to it. 'matched' is only
# the 1:1 case — 'consolidated' (1 deposit -> N invoices), 'split' (N -> 1) and
# 'manual' (hand-entered reconciliation) are equally settled. Counting only
# 'matched' understated collections and the collection rate.
SETTLED_STATUSES = ("matched", "consolidated", "split", "manual")


def fetch_all_data(conn, scan_years: set) -> list[dict]:
    """Return all invoices + their match data as a list of dicts."""
    rows = conn.execute("""
        SELECT
            i.id            AS invoice_id,
            i.project_co,
            i.customer,
            i.invoice_month,
            i.invoice_year,
            i.total_amount  AS invoice_amount,
            i.kwh_usage,
            i.effective_rate,
            i.pdf_path      AS invoice_pdf,
            i.parse_status  AS invoice_parse_status,
            m.match_status,
            m.match_confidence,
            m.amount_delta,
            m.days_to_payment,
            m.notes         AS match_notes,
            d.txn_date      AS payment_date,
            d.description   AS payment_desc,
            d.amount        AS payment_amount,
            d.bank,
            d.account_number,
            -- Cash actually applied to THIS invoice. payment_amount is the whole
            -- deposit, which double-counts when one deposit covers several
            -- invoices (consolidated) and understates when several deposits cover
            -- one (split). Summing the link allocations is correct in both cases.
            (SELECT COALESCE(SUM(l.allocation_amount), 0)
               FROM deposit_invoice_links l
              WHERE l.invoice_id = i.id) AS allocated_amount
        FROM ppa_invoices i
        LEFT JOIN ar_matches m ON m.invoice_id = i.id
        LEFT JOIN bank_deposits d ON d.id = m.deposit_id
        WHERE i.invoice_year IN ({})
        ORDER BY i.project_co, i.invoice_year, i.invoice_month
    """.format(",".join("?" * len(scan_years))), list(scan_years)).fetchall()

    return [dict(r) for r in rows]

# ---------------------------------------------------------------------------
# Summary tab
# ---------------------------------------------------------------------------

def partial_shortfall(row: dict) -> float:
    """What a partial match still leaves owing: invoice minus the deposit that
    nearly covered it, never negative (an overpayment is not negative AR)."""
    return max((row["invoice_amount"] or 0) - (row.get("payment_amount") or 0), 0.0)


def build_summary(ws, rows: list[dict], run_dt: str):
    ws.title = "Summary"
    ws.sheet_view.showGridLines = False

    # Title
    ws.merge_cells("A1:H1")
    _h(ws, 1, 1, f"{COMPANY_NAME} — AR Reconciliation Report", font=TITLE_FONT,
       alignment=Alignment(horizontal="left"))
    _h(ws, 2, 1, f"Generated: {run_dt}", font=NORMAL_FONT)
    ws.row_dimensions[1].height = 24

    # Portfolio summary table (row 4+)
    _h(ws, 4, 1, "Portfolio Summary", font=BOLD_FONT)

    total_invoiced  = sum(r["invoice_amount"] or 0 for r in rows)
    total_collected = sum(r["allocated_amount"] or 0 for r in rows
                          if r["match_status"] in SETTLED_STATUSES)
    total_partial   = sum(r["invoice_amount"] or 0 for r in rows if r["match_status"] == "partial")
    # Open AR = unmatched invoices in full + each partial's shortfall (invoice
    # minus the deposit that nearly covered it); partials were in neither
    # Open AR nor Collected.
    total_open      = sum(
        (r["invoice_amount"] or 0) if r["match_status"] == "unmatched"
        else partial_shortfall(r) if r["match_status"] == "partial" else 0
        for r in rows)
    total_unknown   = sum(1 for r in rows if r["invoice_amount"] is None)
    n_matched      = sum(1 for r in rows if r["match_status"] == "matched")
    n_consolidated = sum(1 for r in rows if r["match_status"] == "consolidated")
    n_split        = sum(1 for r in rows if r["match_status"] == "split")
    n_manual       = sum(1 for r in rows if r["match_status"] == "manual")
    n_settled      = sum(1 for r in rows if r["match_status"] in SETTLED_STATUSES)
    n_partial   = sum(1 for r in rows if r["match_status"] == "partial")
    n_unmatched = sum(1 for r in rows if r["match_status"] == "unmatched")
    n_no_match  = sum(1 for r in rows if r["match_status"] is None)
    n_total     = len(rows)
    collection_rate = (n_settled / n_total) if n_total else 0

    summary_data = [
        ("Total Invoices",          n_total,            None),
        ("  Matched (paid)",        n_matched,          GREEN_FILL),
        ("  Consolidated (paid)",   n_consolidated,     GREEN_FILL),
        ("  Split (paid)",          n_split,            GREEN_FILL),
        ("  Manual (paid)",         n_manual,           BLUE_FILL),
        ("  Partial (review)",      n_partial,          YELLOW_FILL),
        ("  Unmatched (open AR)",   n_unmatched,        RED_FILL),
        ("  Not yet matched",       n_no_match,         GREY_FILL),
        ("", "", None),
        ("Total Invoiced ($)",      total_invoiced,     None),
        ("Total Collected ($)",     total_collected,    GREEN_FILL),
        ("Open AR ($)",             total_open,         RED_FILL),
        ("Partial / Review ($)",    total_partial,      YELLOW_FILL),
        ("", "", None),
        ("Collection Rate",         collection_rate,    None),
        ("Invoices w/ no amount",   total_unknown,      GREY_FILL),
    ]

    for i, (label, value, fill) in enumerate(summary_data, start=5):
        if not label:
            continue
        _h(ws, i, 1, label, font=NORMAL_FONT)
        cell = ws.cell(row=i, column=2, value=value)
        cell.font = BOLD_FONT
        if isinstance(value, float) and value < 100 and label == "Collection Rate":
            cell.number_format = PCT_FORMAT
        elif isinstance(value, float):
            cell.number_format = USD_FORMAT
        if fill:
            cell.fill = fill

    # Per-LLC breakdown (col 4+)
    _h(ws, 4, 4, "By LLC", font=BOLD_FONT)
    _header_row(ws, 5, ["LLC", "Customer", "Invoices", "Paid", "Open AR ($)", "Rate"],
                start_col=4)

    llc_groups: dict[str, list] = {}
    for r in rows:
        llc_groups.setdefault(r["project_co"], []).append(r)

    row_idx = 6
    for project_co, llc_rows in sorted(llc_groups.items()):
        n   = len(llc_rows)
        n_m = sum(1 for r in llc_rows if r["match_status"] in SETTLED_STATUSES)
        open_ar = sum(
            (r["invoice_amount"] or 0) if r["match_status"] == "unmatched"
            else partial_shortfall(r) if r["match_status"] == "partial" else 0
            for r in llc_rows)
        rate = n_m / n if n else 0
        customer = llc_rows[0]["customer"] if llc_rows else ""

        fill = GREEN_FILL if rate >= 0.95 else (YELLOW_FILL if rate >= 0.7 else RED_FILL)

        _h(ws, row_idx, 4, project_co, font=NORMAL_FONT, border=THIN_BORDER)
        _h(ws, row_idx, 5, customer, font=NORMAL_FONT, border=THIN_BORDER)
        _h(ws, row_idx, 6, n, font=NORMAL_FONT, border=THIN_BORDER)
        _h(ws, row_idx, 7, n_m, font=NORMAL_FONT, border=THIN_BORDER, fill=fill)
        _h(ws, row_idx, 8, open_ar, font=NORMAL_FONT, border=THIN_BORDER,
           number_format=USD_FORMAT, fill=(RED_FILL if open_ar > 0 else None))
        cell = _h(ws, row_idx, 9, rate, font=NORMAL_FONT, border=THIN_BORDER,
                  number_format=PCT_FORMAT)
        row_idx += 1

    # Aging (rough)
    _h(ws, row_idx + 1, 4, "Aging (Unmatched Invoices)", font=BOLD_FONT)
    _header_row(ws, row_idx + 2, ["Bucket", "Count", "Amount ($)"], start_col=4)
    today = datetime.now()
    buckets = {"0-30 days": [], "31-60 days": [], "61-90 days": [], "90+ days": []}
    for r in rows:
        if r["match_status"] != "unmatched":
            continue
        inv_y, inv_m = r["invoice_year"], r["invoice_month"]
        age_days = (today.year - inv_y) * 365 + (today.month - inv_m) * 30
        if age_days <= 30:
            buckets["0-30 days"].append(r)
        elif age_days <= 60:
            buckets["31-60 days"].append(r)
        elif age_days <= 90:
            buckets["61-90 days"].append(r)
        else:
            buckets["90+ days"].append(r)

    for i, (bucket, b_rows) in enumerate(buckets.items(), start=row_idx + 3):
        fill = [GREEN_FILL, YELLOW_FILL, RED_FILL, RED_FILL][list(buckets.keys()).index(bucket)]
        _h(ws, i, 4, bucket, font=NORMAL_FONT, border=THIN_BORDER, fill=fill)
        _h(ws, i, 5, len(b_rows), font=NORMAL_FONT, border=THIN_BORDER)
        _h(ws, i, 6, sum(r["invoice_amount"] or 0 for r in b_rows),
           font=NORMAL_FONT, border=THIN_BORDER, number_format=USD_FORMAT)

    _auto_width(ws)

# ---------------------------------------------------------------------------
# Detail tab
# ---------------------------------------------------------------------------

DETAIL_HEADERS = [
    "Project Co", "Customer", "Period", "Invoice ($)",
    "kWh", "Rate ($/kWh)", "Status",
    "Payment Date", "Payment ($)", "Δ Amount ($)", "Days to Pay",
    "Bank", "Account", "Payment Description", "Notes",
]

def build_detail(ws, rows: list[dict]):
    ws.title = "Detail"
    ws.sheet_view.showGridLines = False
    ws.freeze_panes = "A2"

    _header_row(ws, 1, DETAIL_HEADERS)

    for row_idx, r in enumerate(rows, start=2):
        period = f"{MONTH_NAMES.get(r['invoice_month'], '?')} {r['invoice_year']}"
        status = r["match_status"] or "pending"
        fill = _status_fill(status)

        vals = [
            r["project_co"],
            r["customer"],
            period,
            r["invoice_amount"],
            r["kwh_usage"],
            r["effective_rate"],
            status.upper(),
            r["payment_date"],
            r["payment_amount"],
            r["amount_delta"],
            r["days_to_payment"],
            r["bank"],
            r["account_number"],
            (r["payment_desc"] or "")[:80] if r["payment_desc"] else "",
            r["match_notes"] or "",
        ]

        for col, val in enumerate(vals, start=1):
            cell = ws.cell(row=row_idx, column=col, value=val)
            cell.font = NORMAL_FONT
            cell.border = THIN_BORDER
            if col in (4, 9, 10):  # dollar amounts
                cell.number_format = USD_FORMAT
            elif col == 5:  # kWh
                cell.number_format = '#,##0.0'
            elif col == 6:  # rate
                cell.number_format = '0.00000'
            if fill:
                cell.fill = fill

    _auto_width(ws)
    ws.auto_filter.ref = f"A1:{get_column_letter(len(DETAIL_HEADERS))}1"

# ---------------------------------------------------------------------------
# Unmatched tab
# ---------------------------------------------------------------------------

def build_unmatched(ws, rows: list[dict]):
    ws.title = "Unmatched"
    ws.sheet_view.showGridLines = False

    unmatched = [r for r in rows if r["match_status"] == "unmatched"]

    _h(ws, 1, 1, f"Unmatched Invoices — Action Required ({len(unmatched)} items)", font=BOLD_FONT)
    if not unmatched:
        _h(ws, 2, 1, "All invoices matched!", font=NORMAL_FONT, fill=GREEN_FILL)
        return

    headers = ["Project Co", "Customer", "Period", "Invoice ($)", "kWh", "Notes"]
    _header_row(ws, 2, headers)

    for i, r in enumerate(unmatched, start=3):
        period = f"{MONTH_NAMES.get(r['invoice_month'], '?')} {r['invoice_year']}"
        vals = [r["project_co"], r["customer"], period, r["invoice_amount"],
                r["kwh_usage"], r["match_notes"] or ""]
        for col, val in enumerate(vals, start=1):
            cell = ws.cell(row=i, column=col, value=val)
            cell.font = NORMAL_FONT
            cell.border = THIN_BORDER
            cell.fill = RED_FILL
            if col == 4:
                cell.number_format = USD_FORMAT

    _auto_width(ws)

# ---------------------------------------------------------------------------
# Partial tab
# ---------------------------------------------------------------------------

def build_partial(ws, rows: list[dict]):
    ws.title = "Partial"
    ws.sheet_view.showGridLines = False

    partial = [r for r in rows if r["match_status"] == "partial"]

    _h(ws, 1, 1, f"Partial Matches — Review Required ({len(partial)} items)", font=BOLD_FONT)
    if not partial:
        _h(ws, 2, 1, "No partial matches.", font=NORMAL_FONT, fill=GREEN_FILL)
        return

    headers = ["Project Co", "Customer", "Period", "Invoice ($)", "Payment ($)", "Δ ($)", "Payment Date", "Description"]
    _header_row(ws, 2, headers)

    for i, r in enumerate(partial, start=3):
        period = f"{MONTH_NAMES.get(r['invoice_month'], '?')} {r['invoice_year']}"
        vals = [r["project_co"], r["customer"], period,
                r["invoice_amount"], r["payment_amount"],
                r["amount_delta"], r["payment_date"],
                (r["payment_desc"] or "")[:60]]
        for col, val in enumerate(vals, start=1):
            cell = ws.cell(row=i, column=col, value=val)
            cell.font = NORMAL_FONT
            cell.border = THIN_BORDER
            cell.fill = YELLOW_FILL
            if col in (4, 5, 6):
                cell.number_format = USD_FORMAT

    _auto_width(ws)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def generate_report(cfg: dict, conn, output_path: Path, scan_years: set):
    run_dt = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    rows = fetch_all_data(conn, scan_years)
    if not rows:
        print("No invoice data found in database. Run scan steps first.")
        return None

    wb = openpyxl.Workbook()
    # Remove default sheet
    wb.remove(wb.active)

    ws_summary   = wb.create_sheet("Summary")
    ws_detail    = wb.create_sheet("Detail")
    ws_unmatched = wb.create_sheet("Unmatched")
    ws_partial   = wb.create_sheet("Partial")

    print("  Building Summary tab...")
    build_summary(ws_summary, rows, run_dt)

    print("  Building Detail tab...")
    build_detail(ws_detail, rows)

    print("  Building Unmatched tab...")
    build_unmatched(ws_unmatched, rows)

    print("  Building Partial tab...")
    build_partial(ws_partial, rows)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(output_path))
    print(f"\nReport saved: {output_path}")
    return output_path

def main():
    parser = argparse.ArgumentParser(description="Generate Excel AR report")
    parser.add_argument("--year", type=int, nargs="+")
    parser.add_argument("--output", type=str, help="Output .xlsx path")
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    sys.path.insert(0, str(SCRIPT_DIR))
    from db_init import get_db
    db_path = PROJECT_DIR / cfg["db_path"]
    conn = get_db(str(db_path))

    scan_years = set(args.year) if args.year else set(cfg["scan_years"])

    today = datetime.now().strftime("%Y-%m-%d")
    if args.output:
        output_path = Path(args.output)
    else:
        output_path = PROJECT_DIR / cfg["reports_dir"] / f"AR_Report_{today}.xlsx"

    print(f"Generating AR report for years: {sorted(scan_years)}")
    generate_report(cfg, conn, output_path, scan_years)
    conn.close()

if __name__ == "__main__":
    main()
