"""
Step 2 — Build Excel Cash Management Report

Reads balances/YYYY-MM_balances.json + payments/YYYY-MM_payments.json and
produces reports/YYYY-MM_cash_management.xlsx with:
  - Cover summary (totals, shortfalls, flags)
  - Detail tab: one row per LLC with control / operating balances,
    payment due, surplus/deficit, colour-coded

Usage:
  python scripts/2_build_report.py --month 2026-05
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    import openpyxl
    from openpyxl.styles import (
        Font, PatternFill, Alignment, Border, Side, numbers  # noqa: F401 — availability probe
    )
    from openpyxl.utils import get_column_letter
except ImportError:
    print("openpyxl not installed. Run: pip install openpyxl --break-system-packages")
    raise

BASE_DIR = Path(__file__).parent.parent

# -- Company config -----------------------------------------------------------
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
from core.config_loader import get_config, module_config_path
_company     = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))

# ── Colour palette ────────────────────────────────────────────────
COL_HEADER_DARK = "1F3864"   # dark navy
COL_HEADER_MID  = "2E75B6"   # medium blue
COL_WHITE       = "FFFFFF"
COL_SURPLUS     = "C6EFCE"   # light green
COL_SURPLUS_FNT = "276221"
COL_DEFICIT     = "FFC7CE"   # light red
COL_DEFICIT_FNT = "9C0006"
COL_WARN        = "FFEB9C"   # yellow
COL_WARN_FNT    = "9C6500"
COL_ALT_ROW     = "EBF3FB"   # very light blue

def make_fill(hex_color: str) -> PatternFill:
    return PatternFill("solid", fgColor=hex_color)

def make_font(bold=False, color="000000", size=11) -> Font:
    return Font(bold=bold, color=color, size=size, name="Calibri")

def thin_border() -> Border:
    s = Side(style="thin", color="BFBFBF")
    return Border(left=s, right=s, top=s, bottom=s)

def usd(val: float) -> str:
    return f"${val:,.2f}"

# ── Month label ───────────────────────────────────────────────────

def month_label(month_str: str) -> str:
    dt = datetime.strptime(month_str, "%Y-%m")
    return dt.strftime("%B %Y")

# ── DB fallback for balances ──────────────────────────────────────

def _has_control_account(cfg: dict) -> bool:
    num = str(cfg.get("control_account_number") or "").strip()
    return bool(num) and num.lower() != "xxx" and not num.startswith("FILL_IN")


def assess_llc_row(bal: dict | None, pay: dict, cfg: dict) -> dict:
    """One Detail row's numbers and status.

    A balance that was not fetched is NOT FETCHED — never $0.00. The tracked
    entities template holds one placeholder entity, so a same-day re-run after a
    partial fetch used to render every unfetched LLC as a $0.00 SHORTFALL (or,
    worse, a spurious surplus). Totals must skip these rows, not add 0.
    """
    pay_amount = pay.get("amount", 0.0)
    pay_type = pay.get("payment_type", cfg.get("payment_type", "sale_leaseback"))
    out = {"pay_amount": pay_amount, "pay_type": pay_type,
           "payee": pay.get("payee", ""), "notes": pay.get("notes", ""),
           "ctrl_bal": None, "oper_bal": None, "total_avail": None, "surplus": None}
    bal = bal or {}
    oper = bal.get("operating_balance")
    ctrl = bal.get("control_balance")
    if ctrl is None and not _has_control_account(cfg):
        ctrl = 0.0     # no control account exists: 0 is a fact here, not a guess
    if oper is None or ctrl is None:
        out["status"] = "? NOT FETCHED"
        out["ctrl_bal"], out["oper_bal"] = ctrl, oper
        return out
    total = ctrl + oper
    surplus = total - pay_amount
    out.update(ctrl_bal=ctrl, oper_bal=oper, total_avail=total, surplus=surplus)
    if pay_amount == 0:
        out["status"] = "⚠ AMOUNT MISSING"
    elif surplus < 0:
        out["status"] = "✗ SHORTFALL"
    elif surplus < pay_amount * 0.10:
        out["status"] = "⚠ LOW BUFFER"
    else:
        out["status"] = "✓ OK"
    return out


def _load_balances_from_db(month: str) -> dict | None:
    """Reconstruct the balances JSON structure from cash_balances in DB."""
    _REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    try:
        from db.connection import get_connection
        with get_connection("office_manager") as conn:
            rows = conn.execute(
                """SELECT project_co, account_type, balance, fetch_method, fetched_at::text
                   FROM cash_balances
                   WHERE month = ?
                   ORDER BY project_co, account_type""",
                (month,)
            ).fetchall()
    except Exception as e:
        print(f"  DB error: {e}")
        return None

    if not rows:
        return None

    balances: dict = {}
    fetched_at = None
    for r in rows:
        llc = r["project_co"]
        if llc not in balances:
            balances[llc] = {"control_balance": None, "operating_balance": None,
                             "bank": None, "fetch_method": r["fetch_method"]}
        # NULL stays None (not fetched) — never coerced to 0.0
        val = None if r["balance"] is None else float(r["balance"])
        if r["account_type"] == "control":
            balances[llc]["control_balance"] = val
        elif r["account_type"] == "operating":
            balances[llc]["operating_balance"] = val
        if fetched_at is None and r["fetched_at"]:
            fetched_at = str(r["fetched_at"])[:19]

    return {"month": month, "fetched_at": fetched_at or "unknown",
            "mode": "db_reconstructed", "balances": balances, "errors": []}


def _load_payments_from_db(month: str) -> dict | None:
    """Reconstruct the payments JSON structure from cash_payments in DB."""
    _REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    try:
        from db.connection import get_connection
        with get_connection("office_manager") as conn:
            rows = conn.execute(
                """SELECT project_co, payment_type, amount, payee, due_day, notes, source
                   FROM cash_payments
                   WHERE month = ?
                   ORDER BY project_co""",
                (month,)
            ).fetchall()
    except Exception as e:
        print(f"  DB error: {e}")
        return None

    if not rows:
        return None

    payments = {
        "_month": month,
        "_note": "Auto-reconstructed from cash_payments DB table",
    }
    for r in rows:
        payments[r["project_co"]] = {
            "payment_type": r["payment_type"] or "sale_leaseback",
            "amount": float(r["amount"]) if r["amount"] else 0.0,
            "payee": r["payee"] or "",
            "due_day": r["due_day"] or 25,
            "notes": r["notes"] or "",
            "source": r["source"] or "",
        }

    return payments


# ── Main ──────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", required=True)
    parser.add_argument("--payments-file", default=None,
                        help="Read payments from this file only (a dry run's plan): "
                             "no DB fallback, nothing written")
    args = parser.parse_args()
    month = args.month

    # Load data
    bal_file  = BASE_DIR / "balances" / f"{month}_balances.json"
    pay_file  = BASE_DIR / "payments" / f"{month}_payments.json"
    cfg_file  = module_config_path("cash-management", "bank-config.json")

    # Balances: JSON file first, DB fallback (file lost on container rebuild)
    if bal_file.exists():
        with open(bal_file, encoding="utf-8") as f:
            bal_data = json.load(f)
    else:
        print(f"  ⚠ {bal_file.name} not found — reconstructing from DB...")
        bal_data = _load_balances_from_db(month)
        if bal_data is None:
            print(f"  ✗ No balances found in DB for {month}. Run Step 1 first.")
            sys.exit(1)
        # Write JSON so subsequent steps don't need the DB
        bal_file.parent.mkdir(exist_ok=True)
        with open(bal_file, "w", encoding="utf-8") as f:
            json.dump(bal_data, f, indent=2)
        print(f"  ✓ Reconstructed from DB and saved to {bal_file.name}")

    # Payments: a dry run's plan, else JSON file first, DB fallback (file
    # lost on container rebuild)
    if args.payments_file:
        plan = Path(args.payments_file)
        if not plan.exists():
            print(f"  ✗ --payments-file {plan} does not exist.")
            sys.exit(1)
        with open(plan, encoding="utf-8") as f:
            pay_data = json.load(f)
    elif pay_file.exists():
        with open(pay_file, encoding="utf-8") as f:
            pay_data = json.load(f)
    else:
        print(f"  ⚠ {pay_file.name} not found — reconstructing from DB...")
        pay_data = _load_payments_from_db(month)
        if pay_data is None:
            print(f"  ✗ No payments found in DB for {month}. Run the pipeline via run-cash-management.py first.")
            sys.exit(1)
        pay_file.parent.mkdir(exist_ok=True)
        with open(pay_file, "w", encoding="utf-8") as f:
            json.dump(pay_data, f, indent=2)
        print(f"  ✓ Reconstructed payments from DB and saved to {pay_file.name}")

    with open(cfg_file,  encoding="utf-8") as f: cfg_data  = json.load(f)

    balances  = bal_data["balances"]
    fetched   = bal_data.get("fetched_at", "unknown")

    wb = openpyxl.Workbook()

    # ── Sheet 1: Summary ─────────────────────────────────────────
    ws_sum = wb.active
    ws_sum.title = "Summary"
    ws_sum.sheet_view.showGridLines = False

    # Title block
    ws_sum.merge_cells("A1:H1")
    c = ws_sum["A1"]
    c.value = f"{COMPANY_NAME} -- Cash Management Analysis -- {month_label(month)}"
    c.font  = make_font(bold=True, color=COL_WHITE, size=14)
    c.fill  = make_fill(COL_HEADER_DARK)
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws_sum.row_dimensions[1].height = 30

    ws_sum.merge_cells("A2:H2")
    c = ws_sum["A2"]
    c.value = f"Payments due: 25th {month_label(month)}   |   Balances as of: {fetched}   |   Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    c.font  = make_font(color=COL_WHITE, size=10)
    c.fill  = make_fill(COL_HEADER_MID)
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws_sum.row_dimensions[2].height = 18

    ws_sum.append([])  # blank row 3

    # Summary stats (computed below after detail rows)
    # Placeholder — will fill after looping LLCs
    summary_row = 4
    ws_sum.append([])  # row 4 placeholder
    ws_sum.append([])  # row 5 blank

    # ── Sheet 2: Detail ──────────────────────────────────────────
    ws = wb.create_sheet("Detail")
    ws.sheet_view.showGridLines = False

    # Header row
    headers = [
        "Project Co",
        "Bank",
        "Payment Type",
        "Payment Due ($)",
        "Payee",
        "Control Balance ($)",
        "Operating Balance ($)",
        "Total Available ($)",
        "Surplus / Deficit ($)",
        "Status",
        "Notes",
    ]
    ws.append(headers)
    hrow = ws.max_row
    for col_idx, h in enumerate(headers, 1):
        cell = ws.cell(row=hrow, column=col_idx)
        cell.font      = make_font(bold=True, color=COL_WHITE)
        cell.fill      = make_fill(COL_HEADER_DARK)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border    = thin_border()
    ws.row_dimensions[hrow].height = 28

    project_cos = list(cfg_data["llcs"].keys())
    row_data_for_summary = []

    for i, llc in enumerate(project_cos):
        bal = balances.get(llc, {})
        pay = pay_data.get(llc, {})
        cfg = cfg_data["llcs"].get(llc, {})
        bank_key  = cfg.get("bank", "")
        bank_name = cfg_data["banks"].get(bank_key, {}).get("name", bank_key)

        a = assess_llc_row(balances.get(llc), pay, cfg)
        ctrl_bal, oper_bal = a["ctrl_bal"], a["oper_bal"]
        total_avail, surplus = a["total_avail"], a["surplus"]
        pay_amount, pay_type = a["pay_amount"], a["pay_type"]
        payee, notes, status = a["payee"], a["notes"], a["status"]

        row = [
            llc,
            bank_name,
            pay_type.replace("_", " ").title(),
            pay_amount,
            payee,
            ctrl_bal,
            oper_bal,
            total_avail,
            surplus,
            status,
            notes,
        ]
        ws.append(row)
        data_row = ws.max_row

        # Row colour
        alt_fill = make_fill(COL_ALT_ROW) if i % 2 == 0 else None

        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=data_row, column=col_idx)
            cell.border    = thin_border()
            cell.alignment = Alignment(vertical="center", wrap_text=(col_idx in (1, 5, 11)))
            if alt_fill and status == "✓ OK":
                cell.fill = alt_fill

        # Colour-code status and surplus/deficit columns
        surplus_cell = ws.cell(row=data_row, column=9)
        status_cell  = ws.cell(row=data_row, column=10)
        if status == "✗ SHORTFALL":
            surplus_cell.fill = make_fill(COL_DEFICIT)
            surplus_cell.font = make_font(bold=True, color=COL_DEFICIT_FNT)
            status_cell.fill  = make_fill(COL_DEFICIT)
            status_cell.font  = make_font(bold=True, color=COL_DEFICIT_FNT)
        elif status in ("⚠ LOW BUFFER", "⚠ AMOUNT MISSING", "? NOT FETCHED"):
            surplus_cell.fill = make_fill(COL_WARN)
            surplus_cell.font = make_font(bold=True, color=COL_WARN_FNT)
            status_cell.fill  = make_fill(COL_WARN)
            status_cell.font  = make_font(bold=True, color=COL_WARN_FNT)
        else:
            surplus_cell.fill = make_fill(COL_SURPLUS)
            surplus_cell.font = make_font(color=COL_SURPLUS_FNT)
            status_cell.fill  = make_fill(COL_SURPLUS)
            status_cell.font  = make_font(color=COL_SURPLUS_FNT)

        # Number formats
        for col_idx in (4, 6, 7, 8, 9):
            ws.cell(row=data_row, column=col_idx).number_format = '#,##0.00'

        ws.row_dimensions[data_row].height = 22
        row_data_for_summary.append({
            "llc": llc, "pay_amount": pay_amount, "total_avail": total_avail,
            "surplus": surplus, "status": status,
        })

    # ── Totals row ────────────────────────────────────────────────
    ws.append([])
    totals_row = ws.max_row + 1
    # NOT FETCHED rows contribute nothing to availability/surplus (they are
    # unknown, not zero) and are counted in the Flags block.
    measured = [r for r in row_data_for_summary if r["total_avail"] is not None]
    total_pay = sum(r["pay_amount"]   for r in measured)
    total_avl = sum(r["total_avail"]  for r in measured)
    total_sur = sum(r["surplus"]      for r in measured)
    totals = ["TOTAL", "", "", total_pay, "", "", "", total_avl, total_sur, "", ""]
    ws.append(totals)
    totals_row = ws.max_row
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=totals_row, column=col_idx)
        cell.font   = make_font(bold=True, color=COL_WHITE)
        cell.fill   = make_fill(COL_HEADER_MID)
        cell.border = thin_border()
        cell.alignment = Alignment(horizontal="center" if col_idx > 1 else "left", vertical="center")
    for col_idx in (4, 8, 9):
        ws.cell(row=totals_row, column=col_idx).number_format = '#,##0.00'
    ws.row_dimensions[totals_row].height = 22

    # ── Column widths (Detail) ────────────────────────────────────
    col_widths = [38, 22, 16, 17, 28, 18, 18, 17, 18, 15, 30]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ── Summary sheet content ─────────────────────────────────────
    shortfalls  = [r for r in row_data_for_summary if r["status"] == "✗ SHORTFALL"]
    low_buffers = [r for r in row_data_for_summary if r["status"] == "⚠ LOW BUFFER"]
    missing     = [r for r in row_data_for_summary if r["status"] == "⚠ AMOUNT MISSING"]
    not_fetched = [r for r in row_data_for_summary if r["status"] == "? NOT FETCHED"]

    def s_row(ws_s, label, value, bold=False, fill_hex=None):
        ws_s.append([label, "", value])
        r = ws_s.max_row
        for col in (1, 2, 3):
            c = ws_s.cell(row=r, column=col)
            if bold:   c.font = make_font(bold=True)
            if fill_hex: c.fill = make_fill(fill_hex)
        ws_s.merge_cells(f"A{r}:B{r}")
        ws_s.cell(row=r, column=3).alignment = Alignment(horizontal="right")
        ws_s.cell(row=r, column=3).number_format = '#,##0.00'

    def s_hdr(ws_s, text, fill_hex=COL_HEADER_MID):
        ws_s.append([text])
        r = ws_s.max_row
        ws_s.merge_cells(f"A{r}:C{r}")
        ws_s.cell(row=r, column=1).font  = make_font(bold=True, color=COL_WHITE)
        ws_s.cell(row=r, column=1).fill  = make_fill(fill_hex)
        ws_s.cell(row=r, column=1).alignment = Alignment(horizontal="left", vertical="center")
        ws_s.row_dimensions[r].height = 20

    ws_sum.delete_rows(4, 2)  # remove placeholders

    s_hdr(ws_sum, "  Portfolio Totals")
    s_row(ws_sum, "  Total Payments Due",         total_pay, bold=True)
    s_row(ws_sum, "  Total Available (ctrl+oper)", total_avl, bold=True)
    net_fill = COL_SURPLUS if total_sur >= 0 else COL_DEFICIT
    s_row(ws_sum, "  Net Portfolio Surplus / Deficit", total_sur, bold=True, fill_hex=net_fill)
    ws_sum.append([])

    s_hdr(ws_sum, "  Flags")
    flag_rows = [
        (f"  Shortfalls ({len(shortfalls)})", COL_DEFICIT if shortfalls else None),
        (f"  Low Buffer (<10% above payment) ({len(low_buffers)})", COL_WARN if low_buffers else None),
        (f"  Amount Not Set ({len(missing)})", COL_WARN if missing else None),
        (f"  NOT FETCHED - excluded from totals ({len(not_fetched)})",
         COL_WARN if not_fetched else None),
    ]
    for label, fill_hex in flag_rows:
        ws_sum.append([label])
        r = ws_sum.max_row
        ws_sum.merge_cells(f"A{r}:C{r}")
        if fill_hex:
            ws_sum.cell(row=r, column=1).fill = make_fill(fill_hex)

    for llc_row in shortfalls:
        ws_sum.append([f"    ✗ {llc_row['llc']}",  "", llc_row['surplus']])
        r = ws_sum.max_row
        ws_sum.merge_cells(f"A{r}:B{r}")
        ws_sum.cell(row=r, column=3).number_format = '#,##0.00'
        ws_sum.cell(row=r, column=1).fill = make_fill(COL_DEFICIT)
        ws_sum.cell(row=r, column=3).fill = make_fill(COL_DEFICIT)
        ws_sum.cell(row=r, column=1).font = make_font(color=COL_DEFICIT_FNT)
        ws_sum.cell(row=r, column=3).font = make_font(color=COL_DEFICIT_FNT)

    ws_sum.append([])
    ws_sum.append(["  See 'Detail' tab for full per-LLC breakdown."])
    r = ws_sum.max_row
    ws_sum.merge_cells(f"A{r}:C{r}")
    ws_sum.cell(row=r, column=1).font = make_font(color="595959")

    ws_sum.column_dimensions["A"].width = 42
    ws_sum.column_dimensions["B"].width = 12
    ws_sum.column_dimensions["C"].width = 18

    # ── Save ──────────────────────────────────────────────────────
    out_dir = BASE_DIR / "reports"
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f"{month}_cash_management.xlsx"
    wb.save(out_file)
    print(f"✓ Report saved → {out_file}")
    print(f"  Shortfalls: {len(shortfalls)}   Low buffer: {len(low_buffers)}   Missing amounts: {len(missing)}   Not fetched: {len(not_fetched)}")
    if not_fetched:
        print("  NOT FETCHED: " + ", ".join(r["llc"] for r in not_fetched)
              + " (balances unknown - not rendered as $0.00)")

if __name__ == "__main__":
    main()
