"""
2_scan_bank.py — Scan bank statement PDFs and extract deposit/credit transactions.

For each LLC in ar-config.json:
  - Walk the configured statements_dir for each LLC/account
  - Detect statement month/year from filename (many historical naming formats)
  - Apply the per-bank parser to extract credit transactions
  - Store in bank_deposits table (skip if already scanned)

Supported banks:
  Any bank listed in ar-config.json with a parser registered in BANK_PARSERS

Usage:
    python scripts\\2_scan_bank.py
    python scripts\\2_scan_bank.py --year 2026
    python scripts\\2_scan_bank.py --llc "Example Project Co"
    python scripts\\2_scan_bank.py --rescan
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

MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,
    "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# ---------------------------------------------------------------------------
# Statement period inference — handles many historical naming formats
# ---------------------------------------------------------------------------

def infer_statement_period(pdf_path: Path) -> tuple:
    """
    Determine the statement (month, year) from the filename, with fallback
    to reading the first page of the PDF.

    Handles all known naming patterns found in the bank statement folders:
      BankLabel_BankStatement_Entity_Acct_February_2026.pdf   (standard format; PaymentInvoice before 2026-10-21)
      entity_bank-statement_1234567890_2025-06-30.pdf         (YYYY-MM-DD)
      entity_statement_1234567890_01-09-2025.pdf              (DD-MM-YYYY)
      Entity_Bank_Statement_2023-09.pdf                       (YYYY-MM)
      entity_bank_statement_1234567890_jul_2024.pdf           (MMM_YYYY)
      Bank_Statement_28-02-2025.pdf                           (DD-MM-YYYY)

    Returns (month, year) as ints, or (None, None) if unresolvable.
    """
    name = pdf_path.stem  # filename without extension

    # Pattern 1: Standard — ends with _MonthName_YYYY
    m = re.search(
        r"[_\-](January|February|March|April|May|June|July|August|"
        r"September|October|November|December)[_\-](20\d{2})$",
        name, re.IGNORECASE,
    )
    if m:
        return MONTH_MAP[m.group(1).lower()], int(m.group(2))

    # Pattern 2: YYYY-MM-DD anywhere (use YYYY-MM, ignore day)
    m = re.search(r"(20\d{2})[_\-](\d{2})[_\-]\d{2}", name)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            return month, year

    # Pattern 3: DD-MM-YYYY or MM-DD-YYYY
    # Heuristic: if first two-digit group > 12 it must be a day (DD-MM-YYYY)
    m = re.search(r"(\d{2})[_\-](\d{2})[_\-](20\d{2})", name)
    if m:
        a, b, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if a > 12 and 1 <= b <= 12:
            return b, year          # DD-MM-YYYY
        elif 1 <= a <= 12:
            return a, year          # MM-DD-YYYY (or ambiguous — take first as month)

    # Pattern 4: YYYY-MM (no day component)
    m = re.search(r"(20\d{2})[_\-](\d{2})(?:[_\-]|$)", name)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            return month, year

    # Pattern 5: MMM_YYYY or MMM-YYYY (abbreviated month name + year)
    m = re.search(
        r"[_\-](jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[_\-](20\d{2})",
        name, re.IGNORECASE,
    )
    if m:
        return MONTH_MAP[m.group(1).lower()], int(m.group(2))

    # Pattern 6: Full month name anywhere in the name (not at end)
    m = re.search(
        r"[_\-](January|February|March|April|May|June|July|August|"
        r"September|October|November|December)[_\-](20\d{2})",
        name, re.IGNORECASE,
    )
    if m:
        return MONTH_MAP[m.group(1).lower()], int(m.group(2))

    # Pattern 7: Parent folder is "Month YYYY"
    folder = pdf_path.parent.name
    m = re.match(
        r"^(January|February|March|April|May|June|July|August|"
        r"September|October|November|December)\s+(20\d{2})$",
        folder, re.IGNORECASE,
    )
    if m:
        return MONTH_MAP[m.group(1).lower()], int(m.group(2))

    # Pattern 8 (fallback): read first page of PDF and look for statement date
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            if pdf.pages:
                first_page = pdf.pages[0].extract_text() or ""
                # "January 1, 2026" or "January 2026"
                pm = re.search(
                    r"(January|February|March|April|May|June|July|August|"
                    r"September|October|November|December)\s+\d{0,2},?\s*(20\d{2})",
                    first_page, re.IGNORECASE,
                )
                if pm:
                    return MONTH_MAP[pm.group(1).lower()], int(pm.group(2))
                # "01/2026" or "01-2026"
                pm = re.search(r"\b(\d{2})[/\-](20\d{2})\b", first_page)
                if pm:
                    month, year = int(pm.group(1)), int(pm.group(2))
                    if 1 <= month <= 12:
                        return month, year
    except Exception:
        pass

    return None, None

# ---------------------------------------------------------------------------
# Per-bank statement parsers
# ---------------------------------------------------------------------------

def _extract_amount(text: str):
    text = text.replace(",", "").strip()
    try:
        return float(text)
    except ValueError:
        return None

def _parse_date(date_str: str, statement_year: int):
    """Parse date string into YYYY-MM-DD. Falls back to statement_year for MM/DD."""
    date_str = date_str.strip()
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", date_str)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2})$", date_str)
    if m:
        year = 2000 + int(m.group(3))
        return f"{year}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    m = re.match(r"^(\d{1,2})/(\d{1,2})$", date_str)
    if m and statement_year:
        return f"{statement_year}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return None

def parse_fm_bank(full_text: str, statement_month: int, statement_year: int) -> list:
    """Farmers & Merchants Bank: look for Deposits & Credits section."""
    credits = []
    in_deposits_section = False

    for line in full_text.splitlines():
        line = line.strip()
        if not line:
            continue

        if re.search(r"Deposits?\s+and\s+(Other\s+)?Credits?", line, re.IGNORECASE):
            in_deposits_section = True
            continue
        if re.search(r"(Withdrawals?|Checks?\s+Paid|Other\s+Debits?|Service\s+Charges?)",
                     line, re.IGNORECASE) and in_deposits_section:
            in_deposits_section = False
            continue

        if not in_deposits_section:
            continue

        m = re.match(r"^(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s+(.+?)\s+([\d,]+\.\d{2})\s*$", line)
        if m:
            date_str = _parse_date(m.group(1), statement_year)
            desc = m.group(2).strip()
            amount = _extract_amount(m.group(3))
            if amount and amount > 0:
                try:
                    txn_month = int(m.group(1).split("/")[0])
                except Exception:
                    txn_month = statement_month
                credits.append({
                    "txn_date": date_str,
                    "txn_month": txn_month,
                    "txn_year": statement_year,
                    "description": desc,
                    "amount": amount,
                })

    if not credits:
        credits = _generic_credit_extraction(full_text, statement_month, statement_year)
    return credits

def parse_sunwest_bank(full_text: str, statement_month: int, statement_year: int) -> list:
    """SunWest Bank: look for Deposits/Credits column section."""
    credits = []
    in_section = False

    for line in full_text.splitlines():
        line = line.strip()
        if not line:
            continue
        if re.search(r"(Deposits?|Credits?|Other\s+Credits?)", line, re.IGNORECASE) and not in_section:
            if re.search(r"(Date|Description|Balance)", line, re.IGNORECASE):
                in_section = True
            continue
        if re.search(r"(Withdrawals?|Debits?|Checks?\s+Paid)", line, re.IGNORECASE) and in_section:
            in_section = False
            continue
        if not in_section:
            continue

        m = re.match(r"^(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s+(.+?)\s+([\d,]+\.\d{2})\s*$", line)
        if m:
            date_str = _parse_date(m.group(1), statement_year)
            desc = m.group(2).strip()
            amount = _extract_amount(m.group(3))
            if amount and amount > 0:
                try:
                    txn_month = int(m.group(1).split("/")[0])
                except Exception:
                    txn_month = statement_month
                credits.append({
                    "txn_date": date_str,
                    "txn_month": txn_month,
                    "txn_year": statement_year,
                    "description": desc,
                    "amount": amount,
                })

    if not credits:
        credits = _generic_credit_extraction(full_text, statement_month, statement_year)
    return credits

def parse_bluevine(full_text: str, statement_month: int, statement_year: int) -> list:
    """Bluevine: look for Money In / Deposits section."""
    credits = []
    in_section = False

    for line in full_text.splitlines():
        line = line.strip()
        if not line:
            continue
        if re.search(r"(Deposits?|Money\s+In|Credits?)", line, re.IGNORECASE):
            in_section = True
            continue
        if re.search(r"(Withdrawals?|Money\s+Out|Debits?)", line, re.IGNORECASE) and in_section:
            in_section = False
            continue
        if not in_section:
            continue

        m = re.match(r"^(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s+(.+?)\s+([\d,]+\.\d{2})\s*$", line)
        if m:
            date_str = _parse_date(m.group(1), statement_year)
            desc = m.group(2).strip()
            amount = _extract_amount(m.group(3))
            if amount and amount > 0:
                try:
                    txn_month = int(m.group(1).split("/")[0])
                except Exception:
                    txn_month = statement_month
                credits.append({
                    "txn_date": date_str,
                    "txn_month": txn_month,
                    "txn_year": statement_year,
                    "description": desc,
                    "amount": amount,
                })

    if not credits:
        credits = _generic_credit_extraction(full_text, statement_month, statement_year)
    return credits

def parse_nbkc(full_text: str, statement_month: int, statement_year: int) -> list:
    """NBKC: generic extraction."""
    return _generic_credit_extraction(full_text, statement_month, statement_year)

def _generic_credit_extraction(full_text: str, statement_month: int, statement_year: int) -> list:
    """
    Fallback parser: scan every line for date + amounts.
    When a line has 3 amounts assumes debit | credit | balance; takes second-to-last.
    When 2 amounts, takes first (credit | balance pattern).
    """
    credits = []
    for line in full_text.splitlines():
        line = line.strip()
        if not line:
            continue

        m = re.match(r"^(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s+(.+)", line)
        if not m:
            continue

        date_str = m.group(1)
        rest = m.group(2)
        amounts = re.findall(r"[\d,]+\.\d{2}", rest)

        if len(amounts) >= 3:
            credit_amount = _extract_amount(amounts[-2])
        elif len(amounts) == 2:
            credit_amount = _extract_amount(amounts[0])
        else:
            continue

        if credit_amount and credit_amount > 1.0:
            parsed_date = _parse_date(date_str, statement_year)
            desc_part = re.sub(r"[\d,]+\.\d{2}", "", rest).strip()
            desc_part = re.sub(r"\s+", " ", desc_part).strip()
            try:
                txn_month = int(date_str.split("/")[0])
            except Exception:
                txn_month = statement_month

            credits.append({
                "txn_date": parsed_date,
                "txn_month": txn_month,
                "txn_year": statement_year,
                "description": desc_part,
                "amount": credit_amount,
            })

    return credits

BANK_PARSERS = {
    "Farmers & Merchants Bank": parse_fm_bank,
    "SunWest Bank":             parse_sunwest_bank,
    "Bluevine":                 parse_bluevine,
    "NBKC":                     parse_nbkc,
}

# ---------------------------------------------------------------------------
# Main scan
# ---------------------------------------------------------------------------

def scan_bank(cfg: dict, conn, args, store=None):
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

        for acct in llc_cfg["receiving_accounts"]:
            bank_name      = acct["bank"]
            account_number = acct["account_number"]
            account_role   = acct["role"]
            statements_dir = acct["statements_dir"]  # provider-relative path

            if not store.exists(statements_dir):
                print(f"  [WARN] Bank folder not found: {statements_dir}")
                continue

            parser_fn = BANK_PARSERS.get(bank_name, _generic_credit_extraction)

            _pdf_files = store.list_files(statements_dir, "*.pdf") + store.list_files(statements_dir, "*.PDF")
            _seen = {f["name"].lower(): f for f in _pdf_files}
            pdf_files = sorted(_seen.values(), key=lambda f: f["name"])
            if not pdf_files:
                print(f"  [INFO] No PDFs in: {statements_dir}")
                continue

            for pdf_file in pdf_files:
                pdf_str = pdf_file["path"]  # provider-relative path stored in DB

                tmp_path = store.download_to_temp(pdf_str)
                stmt_month, stmt_year = infer_statement_period(tmp_path)

                # Skip if outside our target years (when year is known)
                if stmt_year and stmt_year not in scan_years:
                    if os.path.normcase(str(tmp_path)).startswith(os.path.normcase(_tmpmod.gettempdir())):
                        try: os.unlink(tmp_path)
                        except OSError: pass
                    continue

                # Use 0 as sentinel when period could not be determined
                if stmt_month is None:
                    stmt_month, stmt_year = 0, 0

                # Skip already-scanned (unless --rescan)
                existing_count = conn.execute(
                    "SELECT COUNT(*) AS n FROM bank_deposits WHERE pdf_path = ?", (pdf_str,)
                ).fetchone()["n"]
                if existing_count > 0 and not args.rescan:
                    if os.path.normcase(str(tmp_path)).startswith(os.path.normcase(_tmpmod.gettempdir())):
                        try: os.unlink(tmp_path)
                        except OSError: pass
                    skipped += 1
                    continue

                period_label = f"{stmt_month:02d}/{stmt_year}" if stmt_year else "unknown period"
                print(f"  Scanning [{period_label}]: {pdf_file['name'][:60]}  [{bank_name}]")

                # Extract PDF text
                try:
                    with pdfplumber.open(str(tmp_path)) as pdf:
                        full_text = "\n".join(
                            (page.extract_text() or "") for page in pdf.pages
                        )
                except Exception as e:
                    print(f"    [ERROR] {e}")
                    errors += 1
                    conn.execute(
                        "INSERT INTO scan_log "
                        "(scan_type, pdf_path, status, message, scanned_at) "
                        "VALUES ('bank', ?, 'error', ?, ?)",
                        (pdf_str, str(e), now_iso),
                    )
                    conn.commit()
                    continue
                finally:
                    # Release GDrive temp download once pdfplumber is done
                    if os.path.normcase(str(tmp_path)).startswith(os.path.normcase(_tmpmod.gettempdir())):
                        try: os.unlink(tmp_path)
                        except OSError: pass

                if not full_text.strip():
                    print("    [WARN] Empty text - possibly a scanned image PDF")
                    conn.execute(
                        "INSERT INTO scan_log "
                        "(scan_type, pdf_path, status, message, scanned_at) "
                        "VALUES ('bank', ?, 'error', 'Empty PDF text (image PDF?)', ?)",
                        (pdf_str, now_iso),
                    )
                    conn.commit()
                    errors += 1
                    continue

                # Parse deposits
                credits = parser_fn(full_text, stmt_month, stmt_year)

                # KEY FIX: when the statement year is known, always stamp every
                # transaction with that year. Transaction lines in bank PDFs
                # rarely include the year (they're just MM/DD), so without this
                # the txn_year stays 0 and the matcher can never find them.
                if stmt_year > 0:
                    for txn in credits:
                        if not txn.get("txn_year") or txn["txn_year"] == 0:
                            txn["txn_year"] = stmt_year

                # Delete old rows before reinserting (for --rescan)
                # Must clear child FK rows first (schema v2)
                if args.rescan:
                    dep_ids = [
                        r[0] for r in conn.execute(
                            "SELECT id FROM bank_deposits WHERE pdf_path = ?", (pdf_str,)
                        ).fetchall()
                    ]
                    if dep_ids:
                        ph = ",".join("?" * len(dep_ids))
                        conn.execute(
                            f"DELETE FROM deposit_invoice_links WHERE deposit_id IN ({ph})",
                            dep_ids
                        )
                        conn.execute(
                            f"UPDATE ar_matches SET deposit_id=NULL, match_status='unmatched',"
                            f" match_type='individual', matched_at=CURRENT_TIMESTAMP"
                            f" WHERE deposit_id IN ({ph}) AND match_status != 'manual'",
                            dep_ids
                        )
                    conn.execute(
                        "DELETE FROM bank_deposits WHERE pdf_path = ?", (pdf_str,)
                    )

                for txn in credits:
                    conn.execute(
                        "INSERT INTO bank_deposits "
                        "(entity, bank, account_number, account_role, "
                        " txn_date, txn_month, txn_year, description, amount, "
                        " statement_month, statement_year, pdf_path, parse_status, scanned_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'ok',?)",
                        (
                            project_co, bank_name, account_number, account_role,
                            txn["txn_date"], txn["txn_month"], txn["txn_year"],
                            txn["description"], txn["amount"],
                            stmt_month, stmt_year, pdf_str, now_iso,
                        ),
                    )

                conn.execute(
                    "INSERT INTO scan_log "
                    "(scan_type, pdf_path, status, message, scanned_at) "
                    "VALUES ('bank', ?, 'ok', ?, ?)",
                    (pdf_str, f"{len(credits)} credits extracted", now_iso),
                )
                conn.commit()
                inserted += len(credits)
                print(f"    -> {len(credits)} deposit(s) extracted")

    print(
        f"\nBank scan complete: {inserted} deposits inserted, "
        f"{skipped} files skipped, {errors} errors"
    )
    return inserted, errors

# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Scan bank statement PDFs into AR database")
    parser.add_argument("--year", type=int, nargs="+", help="Limit to specific year(s)")
    parser.add_argument("--llc",  type=str, help="Limit to a single LLC")
    parser.add_argument("--rescan", action="store_true", help="Re-parse already-scanned PDFs")
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    sys.path.insert(0, str(SCRIPT_DIR))
    from db_init import get_db
    db_path = PROJECT_DIR / cfg["db_path"]
    conn = get_db(str(db_path))

    from core.config_loader import get_config
    store = get_storage_provider(get_config("storage"))

    print(f"Database: {db_path}")
    print(f"Scanning bank statements for years: {args.year or cfg['scan_years']}\n")

    scan_bank(cfg, conn, args, store)
    conn.close()

if __name__ == "__main__":
    main()
