#!/usr/bin/env python3
"""
Step 2 -- Monthly PPA Invoicing Pipeline
====================================================
Process the downloaded Site Uptime Report and produce a per-site monthly
uptime summary ready for invoice generation (Step 3).

File format: Multiple site blocks stacked vertically, each separated by a
blank row. Each block has:
  Row A: [blank] | [Site Name repeated across columns]
  Row B: [blank] | [Inverter 1] [Inverter 2] ... [Unweighted Uptime] [Weighted Uptime]
  Row C: [blank] | [%] [%] ...
  Rows D+: [Date] | [daily uptime % per column]
  Row: [blank separator]

Processing goal: For each site, compute the average uptime % across all days
in the month. Prefer "Weighted Site Uptime" column if present, else
"Unweighted Site Uptime", else average of all inverter columns.

Flags:
  ⚠ BELOW THRESHOLD   — avg monthly uptime < uptime_threshold (default 98%)
  🚨 BILLING ISSUE     — any single day uptime dropped below 10%

Usage:
    python 2_process_uptime_report.py                        # auto-detects latest download
    python 2_process_uptime_report.py --input PATH/TO/file.xlsx

Setup:
    pip install openpyxl pandas python-dateutil
"""

import argparse
import json
import structlog
import sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    import pandas as pd  # noqa: F401 — availability probe
except ImportError:
    print("ERROR: Missing libraries. Run:  pip install openpyxl pandas python-dateutil")
    sys.exit(1)

# ─── Configuration ─────────────────────────────────────────────────────────────

DEFAULT_UPTIME_THRESHOLD = 98.0

# Sites whose daily uptime drops below this on ANY day are flagged BILLING ISSUE
BILLING_ISSUE_THRESHOLD = 10.0

# Path to the site→LLC mapping file, relative to this script's location
# Edit site-to-llc.json in the project root to update assignments — do not edit here
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from core.config_loader import module_config_path
SITE_TO_LLC_JSON = module_config_path("ppa-invoicing", "site-to-llc.json")

# -- Company config -----------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
from core.config_loader import get_config
_company     = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))

def load_site_to_llc_map() -> dict:
    """
    Load the site→LLC mapping from site-to-llc.json.
    Returns an empty dict (with a warning) if the file is missing or malformed.
    """
    if not SITE_TO_LLC_JSON.exists():
        log.warning(f"site-to-llc.json not found at: {SITE_TO_LLC_JSON}")
        log.warning("All sites will be marked as unmapped. Create the file to assign LLCs.")
        return {}
    try:
        data = json.loads(SITE_TO_LLC_JSON.read_text(encoding="utf-8"))
        mapping = data.get("site_to_llc", {})
        log.info(f"Loaded {len(mapping)} site→LLC mappings from {SITE_TO_LLC_JSON.name}")
        return mapping
    except (json.JSONDecodeError, KeyError) as e:
        log.error(f"Failed to parse site-to-llc.json: {e}")
        return {}

# ─── Logging ───────────────────────────────────────────────────────────────────

log = structlog.get_logger(__name__)

# ─── Auto-detect input file ────────────────────────────────────────────────────

def find_latest_report(scripts_dir: Path) -> tuple[Path | None, list[str]]:
    cwd = Path.cwd()
    search_dirs = [
        scripts_dir.parent / "downloads",
        cwd,
        cwd / "downloads",
        scripts_dir,
    ]
    seen, unique_dirs = set(), []
    for d in search_dirs:
        key = str(d.resolve())
        if key not in seen:
            seen.add(key)
            unique_dirs.append(d)

    searched, candidates = [], []
    for d in unique_dirs:
        searched.append(str(d))
        if not d.exists():
            continue
        for pattern in ("*uptime*.xlsx", "*_site_uptime_report.xlsx"):
            candidates.extend(d.glob(pattern))

    if not candidates:
        return None, searched
    best = sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[0]
    return best, searched

# ─── Core parser: extract all site blocks from the workbook ───────────────────

def is_site_header_row(ws, r: int) -> bool:
    """
    A site header row has col1 blank and col2 is a non-empty string
    that is the same as col3 (site name is repeated across columns).
    """
    c1 = ws.cell(r, 1).value
    c2 = ws.cell(r, 2).value
    c3 = ws.cell(r, 3).value
    if c1 is not None and str(c1).strip() != '':
        return False
    if not isinstance(c2, str) or not c2.strip():
        return False
    return c2.strip() == (c3.strip() if isinstance(c3, str) else c2.strip())

def parse_site_blocks(ws) -> list[dict]:
    """
    Scan the worksheet row by row and extract all site blocks.
    Returns a list of dicts, each with:
        site_name   : str
        columns     : list of str (inverter/metric names for each data column)
        col_indices : list of int (1-based column indices for data columns)
        data_rows   : list of dict {date: str, values: list of float|None}
    """
    max_row = ws.max_row
    blocks = []
    r = 1

    while r <= max_row:
        if is_site_header_row(ws, r):
            site_name = ws.cell(r, 2).value.strip()

            # Row r+1 = inverter/metric names
            col_indices, col_names = [], []
            header_row = r + 1
            for c in range(2, ws.max_column + 1):
                v = ws.cell(header_row, c).value
                if v is not None and str(v).strip():
                    col_indices.append(c)
                    col_names.append(str(v).strip())
                else:
                    break

            # Rows r+3 onwards are data rows until blank col1
            data_rows = []
            d = r + 3
            while d <= max_row:
                date_val = ws.cell(d, 1).value
                if date_val is None or str(date_val).strip() == '':
                    break
                values = []
                for c in col_indices:
                    raw = ws.cell(d, c).value
                    try:
                        values.append(float(raw) if raw is not None else None)
                    except (TypeError, ValueError):
                        values.append(None)
                data_rows.append({"date": str(date_val).strip(), "values": values})
                d += 1

            blocks.append({
                "site_name"  : site_name,
                "columns"    : col_names,
                "col_indices": col_indices,
                "data_rows"  : data_rows,
                "header_row" : r,
            })
            r = d
        else:
            r += 1

    return blocks

# ─── Uptime calculation per site block ────────────────────────────────────────

def best_uptime_column(columns: list[str]) -> tuple[int | None, str]:
    """
    Choose the best column index (0-based within the block's column list)
    in preference order:
      1. Weighted Site Uptime at 100 W/m²
      2. Unweighted Site Uptime at 100 W/m²
      3. Average of all inverter columns (fallback)
    """
    cols_lower = [c.lower() for c in columns]

    for i, c in enumerate(cols_lower):
        if "weighted site uptime" in c and "unweighted" not in c:
            return i, f"Weighted Site Uptime column: '{columns[i]}'"

    for i, c in enumerate(cols_lower):
        if "unweighted site uptime" in c:
            return i, f"Unweighted Site Uptime column: '{columns[i]}'"

    return None, "Average of all inverter columns (no site-level metric found)"

def format_avg_uptime(avg) -> str:
    """'99.1234%' for a number, 'n/a' for a site with no uptime values.

    A site whose block held no readable values has ``avg_uptime_pct = None``;
    formatting that with ``:.4f`` raised TypeError and aborted the whole run,
    so one blank site stopped every LLC's invoice from being drafted.
    """
    return "n/a" if avg is None else f"{avg:.4f}%"


def compute_site_uptime(block: dict, site_to_llc: dict) -> dict:
    """
    Given a parsed site block, compute the average monthly uptime %,
    and detect billing issues (any day with uptime < BILLING_ISSUE_THRESHOLD).
    """
    site_name = block["site_name"]
    columns   = block["columns"]
    data_rows = block["data_rows"]

    col_idx, strategy = best_uptime_column(columns)

    # Build list of (date, daily_uptime) pairs
    daily_uptimes = []
    daily_pairs = []          # (date_str, pct) — kept for every day, not just issues
    billing_issue_days = []

    for row in data_rows:
        vals = row["values"]
        if col_idx is not None:
            v = vals[col_idx] if col_idx < len(vals) else None
            if v is not None:
                daily_uptimes.append(v)
                daily_pairs.append((row["date"], v))
                if v < BILLING_ISSUE_THRESHOLD:
                    billing_issue_days.append((row["date"], v))
        else:
            valid = [v for v in vals if v is not None]
            if valid:
                day_avg = sum(valid) / len(valid)
                daily_uptimes.append(day_avg)
                daily_pairs.append((row["date"], day_avg))
                if day_avg < BILLING_ISSUE_THRESHOLD:
                    billing_issue_days.append((row["date"], day_avg))

    if not daily_uptimes:
        avg = None
        min_val = None
        days_below_100 = None
    else:
        avg = sum(daily_uptimes) / len(daily_uptimes)
        min_val = min(daily_uptimes)
        days_below_100 = sum(1 for v in daily_uptimes if v < 100)

    # Per-inverter averages
    inverter_avgs = {}
    for ci, cname in enumerate(columns):
        cl = cname.lower()
        if "uptime" in cl and ("weighted" in cl or "unweighted" in cl):
            continue
        col_vals = [r["values"][ci] for r in data_rows
                    if ci < len(r["values"]) and r["values"][ci] is not None]
        if col_vals:
            inverter_avgs[cname] = round(sum(col_vals) / len(col_vals), 4)

    return {
        "site_name"          : site_name,
        "llc"                : site_to_llc.get(site_name, "⚠ Unmapped — Update site-to-llc.json"),
        "avg_uptime_pct"     : round(avg, 4) if avg is not None else None,
        "min_daily_uptime"   : round(min_val, 4) if min_val is not None else None,
        "days_counted"       : len(daily_uptimes),
        "days_below_100"     : days_below_100,
        "billing_issue"      : len(billing_issue_days) > 0,
        "billing_issue_days" : billing_issue_days,   # list of (date, pct) tuples
        "daily_uptimes"      : daily_pairs,          # list of (date, pct) tuples
        "strategy"           : strategy,
        "inverter_avgs"      : inverter_avgs,
        "num_inverters"      : len(inverter_avgs),
    }

# ─── Database persistence ─────────────────────────────────────────────────────

def _to_date(raw: str):
    """Parse a workbook date cell into a date. Returns None if unrecognized.

    The report writes M/D/YYYY; openpyxl yields a datetime for true date cells,
    which str() renders as 'YYYY-MM-DD HH:MM:SS'. Handle both.
    """
    from datetime import datetime as _dt
    txt = str(raw).strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return _dt.strptime(txt, fmt).date()
        except ValueError:
            continue
    return None


def persist_uptime_to_db(results: list[dict]) -> tuple[int, int]:
    """Upsert measured daily uptime into om.site_uptime_daily.

    This is the only path by which real availability reaches the database —
    performance_kpi_daily.availability_pct reads from here. Without it the
    measurement lives only in an Excel workbook, which is how three sites came
    to be reported at 100% availability during months of real downtime.

    Returns (rows_written, rows_skipped_unparseable_date).
    """
    from db.connection import get_connection

    written = skipped = 0
    with get_connection("om") as conn:
        for r in results:
            llc = r.get("llc") or ""
            # Unmapped sites carry a ⚠ placeholder rather than a real LLC.
            project_co = None if llc.startswith("⚠") else llc
            for raw_date, pct in r.get("daily_uptimes", []):
                d = _to_date(raw_date)
                if d is None:
                    skipped += 1
                    continue
                conn.execute(
                    """INSERT INTO site_uptime_daily
                       (monitoring_site, project_co, report_date, uptime_pct, source)
                       VALUES (?, ?, ?, ?, 'ae_uptime_report')
                       ON CONFLICT (monitoring_site, report_date) DO UPDATE SET
                         project_co = EXCLUDED.project_co,
                         uptime_pct = EXCLUDED.uptime_pct""",
                    (r["site_name"], project_co, d.isoformat(), float(pct)),
                )
                written += 1
    return written, skipped


# ─── Excel output ─────────────────────────────────────────────────────────────

COLOR_NAVY    = "1F3864"
COLOR_BLUE    = "2E75B6"
COLOR_WHITE   = "FFFFFF"
COLOR_STRIPE  = "EBF3FB"
COLOR_RED     = "FFCCCC"
COLOR_GREEN   = "C6EFCE"
COLOR_CRIMSON = "C00000"   # billing issue highlight

def write_summary_sheet(wb, results: list[dict], month_label: str, threshold: float):
    ws = wb.active
    ws.title = "Monthly Uptime Summary"

    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ── Title
    ws.merge_cells("A1:J1")
    t = ws["A1"]
    t.value = f"{COMPANY_NAME} -- Monthly Site Uptime Summary -- {month_label}"
    t.font  = Font(bold=True, size=13, color=COLOR_WHITE)
    t.fill  = PatternFill("solid", fgColor=COLOR_NAVY)
    t.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 22

    ws.merge_cells("A2:J2")
    ws["A2"].value = (
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}   |   "
        f"Uptime threshold: {threshold}%   |   "
        f"Billing issue threshold: {BILLING_ISSUE_THRESHOLD}% (any single day)"
    )
    ws["A2"].font  = Font(italic=True, size=9, color="595959")
    ws.row_dimensions[2].height = 14

    # ── Headers (added "Billing Issue" column)
    headers = [
        "Site Name", "LLC", "Avg Uptime %", "Min Daily Uptime %",
        "Days Counted", "Days < 100%", "# Inverters", "Metric Used",
        "Status", "Billing Issue"
    ]
    col_widths = [45, 22, 14, 18, 13, 13, 12, 42, 18, 14]

    for ci, h in enumerate(headers, 1):
        cell = ws.cell(3, ci, h)
        cell.font      = Font(bold=True, color=COLOR_WHITE, size=10)
        cell.fill      = PatternFill("solid", fgColor=COLOR_NAVY)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border    = border
    ws.row_dimensions[3].height = 28

    # ── Data rows
    for ri, r in enumerate(results, 4):
        avg            = r["avg_uptime_pct"]
        ok             = avg is not None and avg >= threshold
        has_billing    = r["billing_issue"]
        fill_color     = COLOR_STRIPE if ri % 2 == 0 else "FFFFFF"

        row_data = [
            r["site_name"],
            r["llc"],
            avg,
            r["min_daily_uptime"],
            r["days_counted"],
            r["days_below_100"],
            r["num_inverters"],
            r["strategy"],
            "NO DATA" if avg is None else ("✓ OK" if ok else "⚠ BELOW THRESHOLD"),
            f"🚨 YES ({len(r['billing_issue_days'])} day(s))" if has_billing else "✓ None",
        ]
        for ci, val in enumerate(row_data, 1):
            cell = ws.cell(ri, ci, val)
            cell.border    = border
            cell.alignment = Alignment(
                horizontal="center" if ci > 1 else "left",
                vertical="center", wrap_text=(ci in (1, 8))
            )
            if ci in (3, 4) and isinstance(val, float):
                cell.number_format = "0.00"

            # Cell-specific colouring
            if ci == 10:   # Billing Issue column
                if has_billing:
                    cell.fill = PatternFill("solid", fgColor="FFD7D7")
                    cell.font = Font(bold=True, color=COLOR_CRIMSON)
                else:
                    cell.fill = PatternFill("solid", fgColor=COLOR_GREEN)
                    cell.font = Font(bold=True, color="375623")
            elif ci == 9:  # Status column
                cell.fill = PatternFill("solid", fgColor=COLOR_GREEN if ok else COLOR_RED)
                cell.font = Font(bold=True, color="375623" if ok else "9C0006")
            elif ci == 3 and isinstance(val, float):
                cell.fill = PatternFill("solid",
                    fgColor=COLOR_GREEN if ok else (COLOR_RED if val < threshold else fill_color))
            else:
                cell.fill = PatternFill("solid", fgColor=fill_color)

        ws.row_dimensions[ri].height = 16

    for ci, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(ci)].width = w
    ws.freeze_panes = "A4"

def write_billing_issues_sheet(wb, results: list[dict], month_label: str):
    """
    Dedicated sheet listing every site that had any day with uptime < 10%,
    with the specific dates and uptime values.
    """
    ws = wb.create_sheet("🚨 Billing Issues")

    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells("A1:F1")
    t = ws["A1"]
    t.value = f"🚨 SITES WITH BILLING ISSUES — {month_label}  (days with uptime < {BILLING_ISSUE_THRESHOLD}%)"
    t.font  = Font(bold=True, size=13, color=COLOR_WHITE)
    t.fill  = PatternFill("solid", fgColor=COLOR_CRIMSON)
    t.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 22

    ws.merge_cells("A2:F2")
    ws["A2"].value = (
        "These sites recorded at least one day where uptime fell below 10%. "
        "Review for potential billing adjustments or force majeure assessment."
    )
    ws["A2"].font      = Font(italic=True, size=9, color="595959")
    ws["A2"].alignment = Alignment(wrap_text=True)
    ws.row_dimensions[2].height = 18

    headers = ["Site Name", "LLC", "Avg Monthly Uptime %", "Issue Date", "Uptime % on Day", "Action Required"]
    col_widths = [45, 22, 20, 14, 18, 40]

    for ci, h in enumerate(headers, 1):
        cell = ws.cell(3, ci, h)
        cell.font      = Font(bold=True, color=COLOR_WHITE, size=10)
        cell.fill      = PatternFill("solid", fgColor=COLOR_CRIMSON)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border    = border
    ws.row_dimensions[3].height = 28

    billing_sites = [r for r in results if r["billing_issue"]]

    if not billing_sites:
        ws.merge_cells("A4:F4")
        ws["A4"].value = "✓ No billing issues detected this month."
        ws["A4"].font  = Font(italic=True, color="375623")
        ws["A4"].fill  = PatternFill("solid", fgColor=COLOR_GREEN)
        ws["A4"].alignment = Alignment(horizontal="center", vertical="center")
    else:
        ri = 4
        for r in billing_sites:
            for issue_date, issue_pct in r["billing_issue_days"]:
                fill = COLOR_STRIPE if ri % 2 == 0 else "FFFFFF"
                row_data = [
                    r["site_name"],
                    r["llc"],
                    r["avg_uptime_pct"],
                    issue_date,
                    round(issue_pct, 2),
                    "Review PPA agreement — assess credit or force majeure applicability",
                ]
                for ci, val in enumerate(row_data, 1):
                    cell = ws.cell(ri, ci, val)
                    cell.border    = border
                    cell.alignment = Alignment(
                        horizontal="left" if ci in (1, 2, 6) else "center",
                        vertical="center", wrap_text=(ci == 6)
                    )
                    cell.fill = PatternFill("solid", fgColor=fill)
                    if ci == 3 and isinstance(val, float):
                        cell.number_format = "0.00"
                    if ci == 5:
                        cell.fill = PatternFill("solid", fgColor="FFD7D7")
                        cell.font = Font(bold=True, color=COLOR_CRIMSON)
                        cell.number_format = "0.00"
                ri += 1

    for ci, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(ci)].width = w
    ws.freeze_panes = "A4"
    ws.sheet_properties.tabColor = "C00000"

def write_inverter_sheet(wb, results: list[dict], month_label: str):
    ws = wb.create_sheet("Inverter Detail")

    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells("A1:D1")
    t = ws["A1"]
    t.value = f"{COMPANY_NAME} -- Inverter Avg Uptime -- {month_label}"
    t.font  = Font(bold=True, size=13, color=COLOR_WHITE)
    t.fill  = PatternFill("solid", fgColor=COLOR_NAVY)
    t.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 22

    headers = ["Site Name", "LLC", "Inverter", "Avg Uptime %"]
    for ci, h in enumerate(headers, 1):
        cell = ws.cell(2, ci, h)
        cell.font      = Font(bold=True, color=COLOR_WHITE, size=10)
        cell.fill      = PatternFill("solid", fgColor=COLOR_BLUE)
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border    = border

    ri = 3
    for r in results:
        for inv_name, avg_pct in r["inverter_avgs"].items():
            fill = COLOR_STRIPE if ri % 2 == 0 else "FFFFFF"
            row_data = [r["site_name"], r["llc"], inv_name, avg_pct]
            for ci, val in enumerate(row_data, 1):
                cell = ws.cell(ri, ci, val)
                cell.border    = border
                cell.alignment = Alignment(
                    horizontal="left" if ci in (1, 3) else "center",
                    vertical="center"
                )
                cell.fill = PatternFill("solid", fgColor=fill)
                if ci == 4:
                    cell.number_format = "0.00"
            ri += 1

    ws.column_dimensions["A"].width = 45
    ws.column_dimensions["B"].width = 22
    ws.column_dimensions["C"].width = 42
    ws.column_dimensions["D"].width = 14
    ws.freeze_panes = "A3"

# ─── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description=f"Process the {COMPANY_NAME} Site Uptime Report for PPA invoicing"
    )
    parser.add_argument(
        "--input", "-i",
        type=Path, required=False, default=None, metavar="PATH",
        help="Path to the downloaded .xlsx (auto-detected from ../downloads/ if omitted)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path, default=None, metavar="DIR",
        help="Output directory (default: ../processed/)",
    )
    parser.add_argument(
        "--uptime-threshold",
        type=float, default=DEFAULT_UPTIME_THRESHOLD, metavar="PCT",
        help=f"Minimum acceptable uptime %% (default: {DEFAULT_UPTIME_THRESHOLD})",
    )
    parser.add_argument(
        "--no-db", action="store_true",
        help="Skip writing measured uptime to om.site_uptime_daily "
             "(for running on a workstation with no database)",
    )
    args = parser.parse_args()

    # ── Resolve input
    if args.input:
        input_path = args.input.resolve()
    else:
        scripts_dir = Path(__file__).parent
        auto, searched = find_latest_report(scripts_dir)
        if auto:
            log.info(f"Auto-detected report: {auto.resolve()}")
            input_path = auto.resolve()
        else:
            log.error("No uptime report found. Searched:")
            for loc in searched:
                log.error(f"  {loc}")
            log.error("Run Step 1 first, or use --input PATH/TO/file.xlsx")
            sys.exit(1)

    if not input_path.exists():
        log.error(f"File not found: {input_path}")
        sys.exit(1)

    # ── Output directory
    if args.output_dir:
        output_dir = args.output_dir.resolve()
    else:
        output_dir = input_path.parent.parent / "processed"
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Derive month label from filename
    stem = input_path.stem
    try:
        month_str   = stem[:7]
        month_label = datetime.strptime(month_str, "%Y-%m").strftime("%B %Y")
    except ValueError:
        month_str   = datetime.now().strftime("%Y-%m")
        month_label = "Unknown Month"

    log.info(f"Processing: {input_path.name}")
    log.info(f"Target month:        {month_label}")
    log.info(f"Uptime threshold:    {args.uptime_threshold}%")
    log.info(f"Billing issue flag:  < {BILLING_ISSUE_THRESHOLD}% on any single day")

    # ── Load site→LLC map from JSON
    site_to_llc = load_site_to_llc_map()

    # ── Parse workbook
    log.info("Loading workbook...")
    wb_in = openpyxl.load_workbook(str(input_path), data_only=True)
    ws    = wb_in["Sheet 1"]
    log.info(f"Workbook loaded — {ws.max_row} rows × {ws.max_column} columns")

    log.info("Parsing site blocks...")
    blocks = parse_site_blocks(ws)
    log.info(f"Found {len(blocks)} site blocks")

    # ── Compute uptime per site
    results = []
    for block in blocks:
        result = compute_site_uptime(block, site_to_llc)
        avg    = result["avg_uptime_pct"]
        billing = "🚨 BILLING ISSUE" if result["billing_issue"] else ""
        flag    = "⚠" if avg is not None and avg < args.uptime_threshold else "✓"
        log.info(
            f"  {flag} {result['site_name']:<55} {format_avg_uptime(avg)} avg  "
            f"({result['days_counted']} days)  {billing}"
        )
        results.append(result)

    # ── Summary stats
    below         = [r for r in results if r["avg_uptime_pct"] is not None
                     and r["avg_uptime_pct"] < args.uptime_threshold]
    billing_sites = [r for r in results if r["billing_issue"]]
    unmapped      = [r["site_name"] for r in results if r["llc"].startswith("⚠")]
    no_data       = [r["site_name"] for r in results if r["avg_uptime_pct"] is None]

    log.info(f"\nSites processed:       {len(results)}")
    log.info(f"Sites below threshold: {len(below)}")
    log.info(f"Sites with billing issues: {len(billing_sites)}")
    log.info(f"Unmapped sites:        {len(unmapped)}")

    if below:
        log.warning("Sites below uptime threshold:")
        for r in below:
            log.warning(f"  {r['site_name']}: {r['avg_uptime_pct']:.4f}%")

    if billing_sites:
        log.warning("SITES WITH BILLING ISSUES (uptime < 10% on at least one day):")
        for r in billing_sites:
            for d, pct in r["billing_issue_days"]:
                log.warning(f"  {r['site_name']}  →  {d}: {pct:.2f}%")

    if no_data:
        log.warning("Sites with NO uptime values this month (not assessed — "
                    "check the source report):")
        for name in no_data:
            log.warning(f"  {name}")

    if unmapped:
        log.warning("Add these to site-to-llc.json in the project root:")
        for s in unmapped:
            log.warning(f"  \"{s}\"")

    # ── Write output workbook
    wb_out = openpyxl.Workbook()
    write_summary_sheet(wb_out, results, month_label, args.uptime_threshold)
    write_billing_issues_sheet(wb_out, results, month_label)
    write_inverter_sheet(wb_out, results, month_label)

    output_path = output_dir / f"{month_str}_uptime_processed.xlsx"
    wb_out.save(str(output_path))
    log.info(f"✓ Output saved → {output_path}")

    # ── Metadata sidecar
    meta = {
        "processed_at"            : datetime.now().isoformat(),
        "input_file"              : str(input_path),
        "target_month"            : month_str,
        "uptime_threshold"        : args.uptime_threshold,
        "billing_issue_threshold" : BILLING_ISSUE_THRESHOLD,
        "sites_processed"         : len(results),
        "sites_below_threshold"   : len(below),
        "sites_with_billing_issues": len(billing_sites),
        "unmapped_sites"          : unmapped,
        "sites_without_uptime_data": no_data,
        "output_file"             : str(output_path),
        "site_results"            : [
            {
                "site"           : r["site_name"],
                "llc"            : r["llc"],
                "avg_uptime_pct" : r["avg_uptime_pct"],
                "days"           : r["days_counted"],
                "billing_issue"  : r["billing_issue"],
                "billing_issue_days": r["billing_issue_days"],
            }
            for r in results
        ],
    }
    meta_path = output_dir / f"{month_str}_processing_metadata.json"
    meta_path.write_text(json.dumps(meta, indent=2))

    # ── Persist measured uptime (the only path to the DB for real availability)
    db_written = db_skipped = 0
    db_error = None
    if args.no_db:
        log.info("--no-db: skipping site_uptime_daily write")
    else:
        try:
            db_written, db_skipped = persist_uptime_to_db(results)
            log.info(f"✓ site_uptime_daily: {db_written} site-day rows upserted")
            if db_skipped:
                log.warning(f"{db_skipped} row(s) had an unparseable date and were skipped")
        except Exception as exc:                       # noqa: BLE001
            # Never fail invoicing over the analytics write — but never let it
            # pass silently either: a missing write means availability goes NULL.
            db_error = str(exc)
            log.warning(f"Could not write site_uptime_daily: {exc}")

    # ── Console summary
    print(f"\n{'='*65}")
    print(f"  Processing complete — {month_label}")
    print(f"  Sites:               {len(results)}")
    print(f"  Below {args.uptime_threshold}%:        {len(below)}")
    print(f"  Billing Issues:      {len(billing_sites)}")
    print(f"  Output:              {output_path}")
    if args.no_db:
        print("  DB uptime rows:      skipped (--no-db)")
    elif db_error:
        print(f"  DB uptime rows:      ⚠ NOT WRITTEN — {db_error}")
    else:
        print(f"  DB uptime rows:      {db_written} upserted"
              + (f", {db_skipped} skipped (bad date)" if db_skipped else ""))
    print(f"{'='*65}")

    if below:
        print(f"\n  ⚠  Sites below {args.uptime_threshold}% uptime threshold:")
        for r in below:
            print(f"     {r['site_name']}: {r['avg_uptime_pct']:.2f}%")

    if billing_sites:
        print(f"\n  🚨 SITES WITH BILLING ISSUES (uptime < {BILLING_ISSUE_THRESHOLD}% on a day):")
        for r in billing_sites:
            print(f"     {r['site_name']}")
            for d, pct in r["billing_issue_days"]:
                print(f"       → {d}: {pct:.2f}%")

    if no_data:
        print("\n  ⚠  Sites with NO uptime values (not assessed):")
        for name in no_data:
            print(f"     {name}")

    if unmapped:
        print("\n  ⚠  Add these to site-to-llc.json (project root) → site_to_llc section:")
        for s in unmapped:
            print(f"     \"{s}\"")

    print("\nNext step — run:")
    print(f"  python scripts\\3_generate_ppa_invoices.py --input {output_path}")

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
