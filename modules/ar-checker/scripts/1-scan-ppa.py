"""
1_scan_ppa.py — Scan PPA billing folders and extract invoice data.

For each LLC in ar-config.json:
  • Walk Project Construction and Operations/{LLC}/PPA Billing/{Month YYYY}/ (Google Drive)
  • For each PDF, extract: billing period, total amount due, kWh, effective rate
    NOTE: Total amount is read from PAGE 0 ONLY (the cover/summary page).
          Pages 1-N are per-site breakdowns and are intentionally ignored for
          the total to avoid double-counting on multi-site invoices.
  • Store results in ppa_invoices table (skip if already scanned)

Usage:
    python scripts\1_scan_ppa.py                    # scan all years in config
    python scripts\1_scan_ppa.py --year 2026        # specific year only
    python scripts\1_scan_ppa.py --llc "Example Project Co"
    python scripts\1_scan_ppa.py --rescan           # re-parse all (overwrite existing)
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import pdfplumber
except ImportError:
    print("ERROR: pdfplumber not installed. Run: pip install pdfplumber --break-system-packages")
    sys.exit(1)

# Resolve paths relative to this script
SCRIPT_DIR  = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
REPO_ROOT   = PROJECT_DIR.parent.parent
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
CONFIG_PATH = module_config_path("ar-checker", "ar-config.json")

import os
import tempfile as _tmpmod
sys.path.insert(0, str(REPO_ROOT))
from core.providers.storage.factory import get_storage_provider

# Month name -> number
MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}
MONTH_NUM_TO_NAME = {v: k.capitalize() for k, v in MONTH_MAP.items()}

# ---------------------------------------------------------------------------
# Payment receipt rejection
# ---------------------------------------------------------------------------
# These patterns identify PDFs that are payment confirmations / check scans
# sitting inside PPA billing folders. They must be rejected before scanning
# so they never land in ppa_invoices.

_PAYMENT_FILENAME_PATTERNS = [
    # Payment receipts / confirmations
    r"check[\s_\-]?payment",
    r"payment[\s_\-]?received",
    r"payment[\s_\-]?receipt",
    r"remittance",
    r"ach[\s_\-]?confirmation",
    r"wire[\s_\-]?confirmation",
    r"deposit[\s_\-]?confirmation",
    r"payment[\s_\-]?confirmation",
    # Shipping / delivery documents (e.g. FedEx tracking PDFs in billing folders)
    r"\bfedex\b",
    r"\busps\b",
    r"\bdhl\b",
    r"delivery\s+\d{6,}",          # "Delivery 870000314290"
    r"tracking[\s_\-]?(number|confirmation|notification)",
    r"shipping[\s_\-]?confirmation",
]

# Text markers that indicate a payment receipt (checked against first page)
_PAYMENT_TEXT_MARKERS = [
    r"check\s+number[\s:]+\d+",
    r"check\s+no\.?\s*\d+",
    r"ach\s+transaction\s+id",
    r"wire\s+transfer\s+confirmation",
    r"remittance\s+advice",
    r"payment\s+confirmation\s+number",
    r"your\s+payment\s+of\s+\$",
    r"payment\s+has\s+been\s+received",
]

# Positive PPA invoice indicators — if any of these are present the file is
# a real invoice even if it also mentions "payment received" somewhere
_PPA_INVOICE_MARKERS = [
    r"TotalAmountDue",
    r"Total\s+Amount\s+Due",
    r"\bNet\d+\b",          # Net15, Net30
    r"Power\s+Purchase\s+Agreement",
    r"Energy\s+Delivered",
    r"\bkWh\b",
    r"Effective\s+[Rr]ate",
    r"\bStem\b",            # Stem Inc — invoice generator
]

def _is_payment_receipt_filename(pdf_path: Path) -> bool:
    """Return True if the filename matches a known payment receipt pattern."""
    name = pdf_path.name
    return any(re.search(pat, name, re.IGNORECASE) for pat in _PAYMENT_FILENAME_PATTERNS)

def _is_payment_receipt_text(text: str) -> bool:
    """
    Return True if the page text looks like a payment receipt rather than a PPA invoice.
    Requires at least one payment marker AND no PPA invoice markers.
    """
    has_payment = any(re.search(p, text, re.IGNORECASE) for p in _PAYMENT_TEXT_MARKERS)
    if not has_payment:
        return False
    has_ppa = any(re.search(p, text, re.IGNORECASE) for p in _PPA_INVOICE_MARKERS)
    return not has_ppa

# ---------------------------------------------------------------------------
# PDF parsing helpers
# ---------------------------------------------------------------------------

def extract_ppa_invoice_data(pdf_path: Path) -> dict:
    """
    Extract key fields from a Stem PPA invoice PDF.
    Returns a dict with keys: total_amount, kwh_usage, effective_rate,
    invoice_period_text, invoice_month, invoice_year, parse_status, parse_notes.

    IMPORTANT: total_amount is extracted from page 0 ONLY (the cover page that
    shows the aggregate total for all sites). Pages 1-N contain per-site
    breakdowns whose individual amounts must not be used as the invoice total.

    Invoice month/year are extracted from the StartDate field in the invoice
    data row (preferred over folder name).
    """
    result = {
        "total_amount": None,
        "kwh_usage": None,
        "effective_rate": None,
        "invoice_period_text": None,
        "invoice_month": None,   # parsed from PDF StartDate (preferred over folder name)
        "invoice_year": None,    # parsed from PDF StartDate (preferred over folder name)
        "parse_status": "ok",
        "parse_notes": "",
    }
    issues = []

    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            if not pdf.pages:
                result["parse_status"] = "failed"
                result["parse_notes"] = "PDF has no pages"
                return result

            # Page 0 = invoice cover/summary page with TOTAL for all sites.
            # Remaining pages are per-site breakdowns -- we intentionally ignore
            # their individual amounts to avoid double-counting.
            first_page_text = pdf.pages[0].extract_text() or ""

            # For metadata fields (billing period, rate, kWh) we scan all pages
            # as a fallback in case the cover page omits them.
            full_text = first_page_text + "\n" + "\n".join(
                (page.extract_text() or "") for page in pdf.pages[1:]
            )
    except Exception as e:
        result["parse_status"] = "failed"
        result["parse_notes"] = f"pdfplumber error: {e}"
        return result

    if not first_page_text.strip():
        result["parse_status"] = "failed"
        result["parse_notes"] = "Empty PDF text (first page)"
        return result

    # Reject payment receipts based on content (text-selectable PDFs only)
    if _is_payment_receipt_text(first_page_text):
        result["parse_status"] = "rejected"
        result["parse_notes"] = "Payment receipt / confirmation — not a PPA invoice"
        return result

    # --- Total amount due (first page only -- avoids picking up per-site subtotals) ---
    #
    # Confirmed Stem invoice structure (page 0):
    #   Header row:  Terms TotalAmountDue TotalEnergyDelivered(kWh) DueDate StartDate EndDate
    #   Data row:    Net15 $31,842.10 151629.05 May15,2026 April1,2026 April30,2026
    #   ...
    #   Summary row: Total 151629.05 31842.10   <- kWh first, dollars second (no $ sign)
    #
    # Note: pdfplumber concatenates column headers without spaces -> "TotalAmountDue"
    amount_patterns = [
        # Primary: "Net15 $31,842.10 ..." -- dollar amount immediately after payment terms
        r"\bNet\d+\s+\$([0-9,]+\.[0-9]{2})",
        # Secondary: Total row -- "Total [kWh] [amount]" -- SECOND number is dollars
        r"(?m)^Total\s+[0-9,]+(?:\.[0-9]+)?\s+([0-9,]+\.[0-9]{2})\s*$",
        # Fallbacks for invoices with explicit labels (spaced or unspaced)
        r"TotalAmountDue\s+([0-9,]+\.[0-9]{2})",
        r"Total\s+Amount\s+Due[:\s\$]+([0-9,]+\.[0-9]{2})",
        r"Total\s+Due[:\s\$]+([0-9,]+\.[0-9]{2})",
        r"Invoice\s+Total[:\s\$]+([0-9,]+\.[0-9]{2})",
        r"Amount\s+Due[:\s\$]+([0-9,]+\.[0-9]{2})",
    ]
    for pat in amount_patterns:
        m = re.search(pat, first_page_text, re.IGNORECASE | re.MULTILINE)  # page 0 only
        if m:
            result["total_amount"] = float(m.group(1).replace(",", ""))
            break
    if result["total_amount"] is None:
        issues.append("total_amount not found")

    # --- kWh usage (page 0 first, then all pages as fallback) ---
    kwh_patterns = [
        # Total row: "Total [kWh] [dollars]" -- FIRST number is kWh
        r"(?m)^Total\s+([0-9,]+(?:\.[0-9]+)?)\s+[0-9,]+\.[0-9]{2}\s*$",
        # Net15 line: "Net15 $amount kWh ..." -- third token is kWh
        r"\bNet\d+\s+\$[0-9,]+\.[0-9]{2}\s+([0-9,]+(?:\.[0-9]+)?)\b",
        # Explicit kWh labels (fallback for other invoice formats)
        r"TotalEnergyDelivered\(kWh\)[^\n]*\n\S+\s+\$[0-9,]+\.[0-9]{2}\s+([0-9,]+(?:\.[0-9]+)?)",
        r"Difference\s*\(usage\)[:\s]+([0-9,]+(?:\.[0-9]+)?)\s*kWh",
        r"Energy\s+Delivered[:\s]+([0-9,]+(?:\.[0-9]+)?)\s*kWh",
        r"Total\s+Usage[:\s]+([0-9,]+(?:\.[0-9]+)?)\s*kWh",
        r"([0-9,]+(?:\.[0-9]+)?)\s*kWh",
    ]
    for pat in kwh_patterns:
        m = re.search(pat, first_page_text, re.IGNORECASE | re.MULTILINE)
        if m:
            result["kwh_usage"] = float(m.group(1).replace(",", ""))
            break
    if result["kwh_usage"] is None:
        # Try remaining pages as a last resort
        for pat in kwh_patterns:
            m = re.search(pat, full_text, re.IGNORECASE | re.MULTILINE)
            if m:
                result["kwh_usage"] = float(m.group(1).replace(",", ""))
                break

    # --- Effective rate (search all pages as fallback) ---
    rate_patterns = [
        r"Effective\s+[Rr]ate[:\s\$]+([0-9]+\.[0-9]+)",
        r"Cost\s+per\s+kWh[:\s\$]+([0-9]+\.[0-9]+)",
        r"Rate\s+schedule[:\s\$]+([0-9]+\.[0-9]+)",
        r"PPA\s+[Rr]ate[:\s\$]+([0-9]+\.[0-9]+)",
        r"\$([0-9]+\.[0-9]{4,})\s*/\s*kWh",
    ]
    for pat in rate_patterns:
        m = re.search(pat, full_text, re.IGNORECASE)
        if m:
            result["effective_rate"] = float(m.group(1))
            break
    # Compute rate from amount / kWh if not found explicitly
    if (result["effective_rate"] is None
            and result["total_amount"]
            and result["kwh_usage"]
            and result["kwh_usage"] > 0):
        result["effective_rate"] = round(result["total_amount"] / result["kwh_usage"], 6)

    # --- Billing period: prefer StartDate from invoice data line (page 0) ---
    #
    # Confirmed Stem invoice data row:
    #   Net15 $amount kWh DueDate April1,2026 April30,2026
    #                                    ^-- StartDate = production month start
    #
    # invoice_month/year are set from StartDate so matching works correctly
    # regardless of which folder the PDF lives in.

    abbr_map = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }

    net_data_pat = (
        r"\bNet\d+\s+\$[0-9,]+\.[0-9]{2}\s+[0-9,]+(?:\.[0-9]+)?\s+"  # Net15 $amount kWh
        r"\S+\s+"                                                        # DueDate token
        r"([A-Za-z]+)\s*(\d{1,2}),?\s*(20\d{2})"                        # StartDate: month day year
    )
    m = re.search(net_data_pat, first_page_text, re.IGNORECASE)
    if m:
        month_str = m.group(1).lower()[:3]
        if month_str in abbr_map:
            result["invoice_month"] = abbr_map[month_str]
            result["invoice_year"] = int(m.group(3))
            result["invoice_period_text"] = f"{m.group(1).capitalize()} {m.group(3)}"

    # Fallback period patterns (for invoices without the Stem Net15 structure)
    if result["invoice_period_text"] is None:
        period_patterns = [
            # "Billing Period: March 1, 2026"
            r"Billing\s+Period[:\s]+([A-Za-z]+)\s+\d{1,2},?\s*(20\d{2})",
            # "For the month of March 2026"
            r"For\s+the\s+[Mm]onth\s+of\s+([A-Za-z]+)\s+(20\d{2})",
            r"Invoice\s+Date[:\s]+([A-Za-z]+)\s+(20\d{2})",
            r"[Ss]tatement\s+Period[:\s]+([A-Za-z]+)\s+(20\d{2})",
            # "March 2026" standalone near top
            r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})\b",
        ]
        for pat in period_patterns:
            m = re.search(pat, full_text, re.IGNORECASE)
            if m:
                result["invoice_period_text"] = m.group(0).strip()
                month_name = m.group(1).lower()[:3] if m.lastindex >= 1 else None
                year_part = m.group(2) if m.lastindex >= 2 else None
                if month_name and month_name in abbr_map and year_part:
                    result["invoice_month"] = abbr_map[month_name]
                    result["invoice_year"] = int(year_part)
                break

    if issues:
        result["parse_status"] = "partial"
        result["parse_notes"] = "; ".join(issues)

    return result

def parse_folder_month_year(folder_name: str) -> tuple:
    """
    Parse a folder name like 'March 2026' or 'Apr-26' into (month, year).
    Returns (None, None) if unrecognised.
    """
    folder_name = folder_name.strip()

    # "Month YYYY" format
    m = re.match(
        r"^(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})$",
        folder_name, re.IGNORECASE,
    )
    if m:
        month = MONTH_MAP[m.group(1).lower()]
        year = int(m.group(2))
        return month, year

    abbr_map = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }

    # "MMM-YY" format (e.g. Apr-26)
    m = re.match(
        r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-(\d{2})$",
        folder_name, re.IGNORECASE,
    )
    if m:
        month = abbr_map[m.group(1).lower()]
        year = 2000 + int(m.group(2))
        return month, year

    # "MMM YYYY" format (e.g. "Jan 2022") — abbreviated month with a full year.
    # Without this, folders named this way were silently skipped entirely.
    m = re.match(
        r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\.?\s+(20\d{2})$",
        folder_name, re.IGNORECASE,
    )
    if m:
        month = abbr_map[m.group(1).lower()]
        year = int(m.group(2))
        return month, year

    return None, None

# ---------------------------------------------------------------------------
# Main scan
# ---------------------------------------------------------------------------

def scan_ppa(cfg: dict, conn, args, store=None):
    from db_init import get_db  # noqa -- already called by caller

    if store is None:
        store = get_storage_provider()

    scan_years = set(args.year) if args.year else set(cfg["scan_years"])
    target_llc = args.llc

    now_iso = datetime.now(timezone.utc).isoformat()
    inserted = 0
    skipped = 0
    errors = 0

    for project_co, llc_cfg in cfg["llcs"].items():
        if target_llc and project_co != target_llc:
            continue

        customer = llc_cfg["customer"]
        base = llc_cfg["ppa_billing_base"]  # provider-relative path

        if not store.exists(base):
            print(f"  [WARN] PPA folder not found, skipping: {base}")
            continue

        # Walk month subfolders
        for mf in sorted(store.list_folders(base), key=lambda f: f["name"]):
            folder_month_num, folder_year_num = parse_folder_month_year(mf["name"])
            if folder_month_num is None:
                print(f"  [SKIP] Unrecognised folder name: {mf['name']}")
                continue
            # Pre-filter by scan_years using folder year (fast path to skip old folders)
            if folder_year_num not in scan_years:
                continue

            # List PDFs — combine *.pdf and *.PDF patterns, deduplicate by lowercase name
            _pdf_files = store.list_files(mf["path"], "*.pdf") + store.list_files(mf["path"], "*.PDF")
            _seen = {f["name"].lower(): f for f in _pdf_files}
            pdf_files = list(_seen.values())
            if not pdf_files:
                print(f"  [WARN] No PDFs in {mf['path']}")
                continue

            for pdf_file in pdf_files:
                pdf_str = pdf_file["path"]  # provider-relative path stored in DB

                # Reject payment receipts by filename before opening the PDF
                if _is_payment_receipt_filename(Path(pdf_file["name"])):
                    print(f"  [REJECT] Payment receipt (not a PPA invoice): {pdf_file['name']}")
                    conn.execute("""
                        INSERT INTO scan_log
                            (scan_type, pdf_path, status, message, scanned_at)
                        VALUES ('ppa', ?, 'rejected', 'Payment receipt — filename match', ?)
                    """, (pdf_str, now_iso))
                    conn.commit()
                    skipped += 1
                    continue

                # Skip if already scanned (unless --rescan)
                existing = conn.execute(
                    "SELECT id FROM ppa_invoices WHERE pdf_path = ?", (pdf_str,)
                ).fetchone()
                if existing and not args.rescan:
                    skipped += 1
                    continue

                print(f"  Scanning: {pdf_file['name']} ({project_co}, {mf['name']})")
                tmp_path = store.download_to_temp(pdf_str)
                data = extract_ppa_invoice_data(tmp_path)
                # Release GDrive temp file now that pdfplumber is done
                if os.path.normcase(str(tmp_path)).startswith(os.path.normcase(_tmpmod.gettempdir())):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

                if data["parse_status"] == "rejected":
                    print(f"  [REJECT] {data['parse_notes']}: {pdf_file['name']}")
                    conn.execute("""
                        INSERT INTO scan_log
                            (scan_type, pdf_path, status, message, scanned_at)
                        VALUES ('ppa', ?, 'rejected', ?, ?)
                    """, (pdf_str, data["parse_notes"], now_iso))
                    conn.commit()
                    skipped += 1
                    continue

                if data["parse_status"] == "failed":
                    print(f"    [ERROR] {data['parse_notes']}")
                    errors += 1
                    conn.execute("""
                        INSERT INTO scan_log
                            (scan_type, pdf_path, status, message, scanned_at)
                        VALUES ('ppa', ?, 'error', ?, ?)
                    """, (pdf_str, data["parse_notes"], now_iso))
                    conn.commit()
                    continue

                if data["parse_status"] == "partial":
                    print(f"    [PARTIAL] {data['parse_notes']}")

                # Prefer month/year extracted from PDF StartDate; fall back to folder name
                inv_month = data["invoice_month"] or folder_month_num
                inv_year  = data["invoice_year"]  or folder_year_num

                if data["invoice_month"] and data["invoice_month"] != folder_month_num:
                    print(f"    [INFO] PDF month ({data['invoice_month']}/{data['invoice_year']}) "
                          f"differs from folder ({folder_month_num}/{folder_year_num}) -- using PDF date")

                if existing and args.rescan:
                    conn.execute("""
                        UPDATE ppa_invoices SET
                            project_co=?, customer=?, invoice_month=?, invoice_year=?,
                            invoice_period_text=?, total_amount=?, kwh_usage=?,
                            effective_rate=?, folder_month=?, parse_status=?,
                            parse_notes=?, scanned_at=?
                        WHERE pdf_path=?
                    """, (
                        project_co, customer, inv_month, inv_year,
                        data["invoice_period_text"], data["total_amount"],
                        data["kwh_usage"], data["effective_rate"],
                        mf["name"], data["parse_status"],
                        data["parse_notes"], now_iso, pdf_str,
                    ))
                else:
                    conn.execute("""
                        INSERT INTO ppa_invoices
                            (project_co, customer, invoice_month, invoice_year,
                             invoice_period_text, total_amount, kwh_usage,
                             effective_rate, pdf_path, folder_month,
                             parse_status, parse_notes, scanned_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT (pdf_path) DO NOTHING
                    """, (
                        project_co, customer, inv_month, inv_year,
                        data["invoice_period_text"], data["total_amount"],
                        data["kwh_usage"], data["effective_rate"],
                        pdf_str, mf["name"],
                        data["parse_status"], data["parse_notes"], now_iso,
                    ))

                conn.execute("""
                    INSERT INTO scan_log
                        (scan_type, pdf_path, status, message, scanned_at)
                    VALUES ('ppa', ?, 'ok', ?, ?)
                """, (pdf_str, data["parse_status"], now_iso))

                conn.commit()
                inserted += 1

                amount_str = f"${data['total_amount']:,.2f}" if data["total_amount"] else "amount unknown"
                print(f"    -> {amount_str}  |  {data.get('kwh_usage', '?')} kWh  |  period: {data['invoice_period_text']}")

    print(f"\nPPA scan complete: {inserted} new/updated, {skipped} skipped, {errors} errors")
    return inserted, errors

# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Scan PPA invoice PDFs into AR database")
    parser.add_argument("--year", type=int, nargs="+", help="Limit to specific year(s), e.g. 2026")
    parser.add_argument("--llc", type=str, help="Limit to a single Project Co (exact match)")
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())

    sys.path.insert(0, str(SCRIPT_DIR))
    from db_init import get_db
    db_path = PROJECT_DIR / cfg["db_path"]
    conn = get_db(str(db_path))

    from core.config_loader import get_config
    store = get_storage_provider(get_config("storage"))

    print(f"Database: {db_path}")
    scan_ppa(cfg, conn, args, store)
    conn.close()

if __name__ == "__main__":
    main()
