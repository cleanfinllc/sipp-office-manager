# -*- coding: utf-8 -*-
"""
fetch_new_invoices.py -- Weekly invoice scanner for {company_name} O&M Manager.

Scans Invoices/OM - * folders for new PDFs (via GDrive API or local
filesystem per config/storage.json), extracts metadata (invoice_num,
invoice_date, amount, cost_type) using three-tier classification:
  1. Keyword match from om-config.json (fast, deterministic)
  2. LLM fallback via local LLM when keywords return Unknown
  3. QBO cross-reference when PDF amount = $0

Skips Heliodyne and Insurance vendors -- those are already covered by
fetch_qbo_costs.py with exact amounts from QBO. Running fetch_qbo_costs.py
BEFORE this script ensures QBO data is in DB for cross-reference.

Writes data/invoice_issues_latest.json for inclusion in weekly report
email (read by 5_report.py).

Usage:
  python scripts\\fetch_new_invoices.py              # full run (insert into DB)
  python scripts\\fetch_new_invoices.py --dry-run    # preview only, no DB write
  python scripts\\fetch_new_invoices.py --export-excel   # dump to Excel, no DB write
  python scripts\\fetch_new_invoices.py --since 2026-01-01  # override start date filter
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))

# Load business config
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, REPO_ROOT)
from core.config_loader import get_config, module_config_path
from core.providers.storage.factory import get_storage_provider
from core.gemini_helper import call_gemini_json, call_gemini_with_images
from core.prompts import render as render_prompt
from core.db_items import per_item
from core.run_health import RunHealth
CONFIG = get_config()
COMPANY_NAME = CONFIG.company_name

from db.connection import get_connection

# Vendors whose costs come entirely from QBO (fetch_qbo_costs.py handles them).
# Skip PDF invoices for these to avoid double-counting. Derived from the
# tenant's vendor_type_map (core/om_vendor_types.py) — vendor names are config.
def _om_config_or_empty() -> dict:
    try:
        with open(module_config_path("om-manager", "om-config.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


from core.om_vendor_types import qbo_covered_vendors  # noqa: E402
from core.om_qbo_payees import (  # noqa: E402
    pdf_vendor_aliases, qbo_sourced_vendors, same_pdf_vendor, vendor_tokens)

QBO_COVERED_VENDORS = qbo_covered_vendors(_om_config_or_empty())

LLM_CONFIDENCE_THRESHOLD = 75   # below this → insert as Unknown + flag for review

# ---------------------------------------------------------------------------
# Config / DB helpers
# ---------------------------------------------------------------------------

def load_config():
    path = module_config_path("om-manager", "om-config.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def load_site_map():
    """Optional AlsoEnergy site alias map, local-first.

    Only `invoice_project_name_map` is consumed, and it is a pure alias layer —
    an unmatched folder falls back to its own parsed project name. So a missing
    file must degrade to {} rather than abort the invoice scan, which is what
    took down the whole weekly-report step.
    """
    path = module_config_path("om-manager", "ae-site-map.json")
    if not os.path.exists(path):
        print(f"  (i) {os.path.basename(str(path))} not found — "
              f"using folder-derived project names (no aliases).")
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def open_db():
    return get_connection("om")

def save_db(conn):
    conn.commit()

# ---------------------------------------------------------------------------
# PDF → image helper (PyMuPDF)
# ---------------------------------------------------------------------------

def _pdf_pages_as_images(file_path, max_pages=2, dpi=150):
    """
    Render up to max_pages pages of a PDF as base64-encoded PNG strings.
    Returns list of b64 strings (empty list on failure).
    Uses PyMuPDF (fitz) — handles both text and scanned image PDFs.
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        return []
    try:
        import base64
        doc    = fitz.open(file_path)
        mat    = fitz.Matrix(dpi / 72, dpi / 72)
        images = []
        for i in range(min(max_pages, len(doc))):
            pix  = doc[i].get_pixmap(matrix=mat, colorspace=fitz.csRGB)
            png  = pix.tobytes("png")
            images.append(base64.b64encode(png).decode())
        doc.close()
        return images
    except Exception as e:
        print(f"    [!] PyMuPDF render error {os.path.basename(file_path)}: {e}")
        return []

def _pdf_text_fitz(file_path, max_pages=4):
    """Extract text from PDF using PyMuPDF (better than pdfplumber for many layouts)."""
    try:
        import fitz
        doc  = fitz.open(file_path)
        text = "\n".join(doc[i].get_text() for i in range(min(max_pages, len(doc))))
        doc.close()
        return text
    except Exception:
        return ""

# ---------------------------------------------------------------------------
# LLM invoice extractor (vision + text)
# ---------------------------------------------------------------------------

# Prompt text is tracked config: config/prompts/om_invoice_extract_*.md (the
# extractor) and om_invoice_cost_type_*.md (the cost-type classifier).

def _parse_gemini_invoice_response(parsed, cost_types):
    """Validate and normalise a Gemini invoice extraction response dict."""
    result = {
        "amount_usd":   float(parsed.get("amount_usd") or 0),
        "invoice_num":  str(parsed["invoice_num"]).strip() if parsed.get("invoice_num") else None,
        "invoice_date": None,
        "cost_type":    None,
        "confidence":   int(parsed.get("confidence", 0)),
    }

    raw_date = parsed.get("invoice_date")
    if raw_date:
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y",
                    "%m/%d/%y", "%d/%m/%Y"):
            try:
                result["invoice_date"] = datetime.strptime(
                    str(raw_date).strip(), fmt).strftime("%Y-%m-%d")
                break
            except ValueError:
                pass

    raw_ct = parsed.get("cost_type")
    if raw_ct:
        for ct in cost_types:
            if ct.lower() == raw_ct.lower() or ct.lower() in raw_ct.lower():
                result["cost_type"] = ct
                break

    return result

def _extract_with_llm(file_path, vendor_name, cost_types, config):
    """
    Extract invoice fields using Gemini. Two-path strategy:

    Path A — Text extraction:
      PyMuPDF extracts text layer → sent to Gemini as a prompt.
      Works for all digitally-created PDFs.

    Path B — Vision extraction (scanned PDFs):
      PyMuPDF renders pages as PNG images → sent to Gemini multimodal.
      Required for scanned / image-only PDFs (e.g. Summit).

    Returns dict {amount_usd, invoice_num, invoice_date, cost_type, confidence}
    or None if Gemini is unavailable.
    """
    max_pages = config.get("llm", {}).get("max_pages", 2)
    system    = render_prompt("om_invoice_extract_system")

    # --- Path A: text extraction ---
    text = _pdf_text_fitz(file_path, max_pages=max_pages).strip()
    if text:
        user = render_prompt(
            "om_invoice_extract_text",
            vendor     = vendor_name,
            cost_types = ", ".join(cost_types),
            text       = text[:3000],
        )
        try:
            parsed = call_gemini_json(system, user)
            if parsed:
                return _parse_gemini_invoice_response(parsed, cost_types)
        except Exception as e:
            print(f"    [!] Gemini text extraction failed: {e}")

    # --- Path B: vision extraction (scanned PDFs) ---
    images = _pdf_pages_as_images(file_path, max_pages=max_pages)
    if not images:
        print(f"    [scanned PDF] {os.path.basename(file_path)} — "
              f"no text layer and no images could be rendered. "
              f"Add amount manually to data/manual_amounts.json.")
        return None

    user = render_prompt(
        "om_invoice_extract_vision",
        vendor     = vendor_name,
        cost_types = ", ".join(cost_types),
    )
    try:
        parsed = call_gemini_with_images(system, user, images)
        if parsed:
            return _parse_gemini_invoice_response(parsed, cost_types)
    except Exception as e:
        print(f"    [!] Gemini vision extraction failed: {e}")
    return None

# ---------------------------------------------------------------------------
# Regex fallback extractors (used when LLM is unavailable)
# ---------------------------------------------------------------------------

def _regex_extract_date(text):
    """Return best invoice date as YYYY-MM-DD string, or None."""
    labelled = [
        r'invoice\s+date[:\s]+(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})',
        r'bill(?:ing)?\s+date[:\s]+(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})',
        r'(?:invoice\s+date|date)[:\s]+([A-Za-z]+ \d{1,2},? \d{4})',
        r'(?:invoice\s+date|statement\s+date|date)[:\s]+(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})',
    ]
    fmts = ["%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%B %d %Y"]
    for pat in labelled:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            raw = m.group(1).strip()
            for fmt in fmts:
                try:
                    return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
                except ValueError:
                    pass
    bare = re.search(r'(\d{1,2}[/\-]\d{1,2}[/\-]\d{4})', text)
    if bare:
        for fmt in ["%m/%d/%Y", "%m-%d-%Y"]:
            try:
                return datetime.strptime(bare.group(1).replace("-", "/"), fmt).strftime("%Y-%m-%d")
            except ValueError:
                pass
    return None

def _regex_extract_invoice_num(text):
    for pat in [
        r'invoice\s*(?:#|no\.?|number)[:\s#]*([A-Z0-9\-]{3,20})',
        r'inv\.?\s*(?:#|no\.?)[:\s#]*([A-Z0-9\-]{3,20})',
        r'reference\s*(?:#|no\.?)[:\s]*([A-Z0-9\-]{3,20})',
    ]:
        m = re.search(pat, text, re.IGNORECASE | re.MULTILINE)
        if m:
            val = m.group(1).strip()
            if val.upper() not in ("NA", "N/A", ""):
                return val
    return None

def _regex_extract_amount(text):
    for pat in [
        r'total\s+amount\s+due[:\s$]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)',
        r'amount\s+due[:\s$]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)',
        r'invoice\s+total[:\s$]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)',
        r'grand\s+total[:\s$]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)',
        r'balance\s+due[:\s$]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)',
        r'total\s+due[:\s$]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)',
    ]:
        m = re.search(pat, text, re.IGNORECASE | re.MULTILINE)
        if m:
            try:
                val = float(m.group(1).replace(",", ""))
                if val > 0:
                    return val
            except ValueError:
                pass
    return 0.0

# ---------------------------------------------------------------------------
# Cost-type classification
# ---------------------------------------------------------------------------

def _classify_keywords(vendor_name, pdf_text, config):
    """
    Keyword match using OM_CONFIG. Returns cost_type string or None.

    Priority order:
      1. vendor_type_map  (exact fragment match on vendor name — most reliable)
      2. classification_keywords on vendor name
      3. classification_keywords on PDF body text
         (Insurance excluded from PDF scan to prevent false positives)
    """
    vendor_type_map = config["paths"].get("vendor_type_map", {})
    kw_map          = config["paths"].get("classification_keywords", {})
    cost_types      = config["paths"].get("cost_types", [])
    vendor_lc       = vendor_name.lower()

    # 1. Config-driven vendor → cost_type map (highest confidence)
    for frag, ct in vendor_type_map.items():
        if frag.lower() in vendor_lc:
            return ct

    # 2. Keyword scan on vendor name only
    for cost_type, keywords in kw_map.items():
        if cost_type not in cost_types:
            continue
        if any(kw.lower() in vendor_lc for kw in keywords):
            return cost_type

    # 3. Keyword scan on PDF body text
    #    Exclude "Insurance" — too many false positives from boilerplate text.
    pdf_lc = (pdf_text or "").lower()
    for cost_type, keywords in kw_map.items():
        if cost_type not in cost_types:
            continue
        if cost_type in ("Insurance", "Accounting / Admin"):
            continue   # must match vendor name, never PDF body
        if any(kw.lower() in pdf_lc for kw in keywords):
            return cost_type

    return None

def _classify_llm(vendor_name, pdf_text, cost_types, config):
    """
    Call Gemini for cost_type classification.
    Returns (cost_type, confidence_int) or ("Unknown", 0) if unavailable.
    """
    try:
        excerpt = (pdf_text or "")[:1500].strip()
        system  = render_prompt("om_invoice_cost_type_system")
        user    = render_prompt(
            "om_invoice_cost_type_user",
            vendor_name     = vendor_name,
            excerpt         = excerpt,
            cost_type_lines = "\n".join(f"- {ct}" for ct in cost_types),
        )
        parsed = call_gemini_json(system, user)
        if not parsed:
            return "Unknown", 0
        ct   = parsed.get("cost_type", "Unknown")
        conf = int(parsed.get("confidence", 0))
        if ct in cost_types:
            return ct, conf
        for known in cost_types:
            if ct.lower() in known.lower() or known.lower() in ct.lower():
                return known, max(conf - 10, 0)
        return "Unknown", 0
    except Exception:
        return "Unknown", 0

def _crossref_qbo_amount(conn, vendor_name, invoice_date, window_days=45):
    """
    Look up a matching QBO record in invoice_history for same vendor
    within window_days of invoice_date. Returns amount or None.
    """
    try:
        from datetime import timedelta
        dt = datetime.strptime(invoice_date, "%Y-%m-%d")
        lo = (dt - timedelta(days=window_days)).strftime("%Y-%m-%d")
        hi = (dt + timedelta(days=window_days)).strftime("%Y-%m-%d")
        vendor_frag = vendor_name.lower().split()[0]  # first word of vendor name

        rows = conn.execute(
            """
            SELECT amount_usd FROM invoice_history
            WHERE source = 'qbo'
              AND invoice_date BETWEEN ? AND ?
              AND LOWER(vendor_name) LIKE ?
              AND amount_usd > 0
            ORDER BY ABS(invoice_date::date - ?::date)
            LIMIT 1
            """,
            (lo, hi, f"%{vendor_frag}%", invoice_date),
        ).fetchone()
        return float(rows["amount_usd"]) if rows else None
    except Exception:
        return None

# ---------------------------------------------------------------------------
# Manual amount overrides
# ---------------------------------------------------------------------------

def _load_manual_amounts():
    """
    Load data/manual_amounts.json — a dict keyed by filename (no path).
    Format:
      {
        "Summit Invoice 5698.pdf":  { "amount_usd": 1234.56, "invoice_num": "5698" },
        "Invoice 5629.pdf":           { "amount_usd":  875.00 }
      }
    Returns empty dict if file doesn't exist.
    """
    path = os.path.join(PROJECT_ROOT, "data", "manual_amounts.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"  [!] Could not read manual_amounts.json: {e}")
        return {}

def _write_manual_amounts_template(flagged_files):
    """
    Write/update data/manual_amounts.json with $0-amount filenames as stubs.
    Only adds entries that don't already exist.
    """
    path = os.path.join(PROJECT_ROOT, "data", "manual_amounts.json")
    existing = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            pass

    added = 0
    for fname in flagged_files:
        if fname not in existing:
            existing[fname] = {"amount_usd": 0.0, "invoice_num": None,
                               "_note": "Fill in amount_usd (and invoice_num if known)"}
            added += 1

    if added:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2)
        print(f"  [manual_amounts.json] Added {added} stub(s) → {path}")
        print("    Fill in amount_usd for each entry, then re-run to import.")

# ---------------------------------------------------------------------------
# Core scan logic
# ---------------------------------------------------------------------------

def _is_complete(row):
    """A stored invoice row that needs no further extraction."""
    return (row["amount_usd"] or 0) > 0 and (row["cost_type"] or "Unknown") != "Unknown"


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _release_tmp(tmp_path):
    if os.path.normcase(str(tmp_path)).startswith(os.path.normcase(tempfile.gettempdir())):
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def probable_duplicate(conn, vendor_name, project_co, invoice_date, amount_usd):
    """An existing invoice with the same vendor, LLC, date and a positive,
    identical amount — or None.

    The same PDF entered invoice_history twice under two numbers (vendor "BLE",
    one $280 bill on one date, as #4778 and #500566): the prompt asks for "invoice
    OR reference number", the two copies read different ones, and the UNIQUE
    (vendor, invoice_num, date) key cannot see through that. Business facts that
    must agree for the same bill are checked instead. A zero amount never
    matches (many unread PDFs share it).
    """
    if not amount_usd or amount_usd <= 0 or not invoice_date:
        return None
    return conn.execute(
        "SELECT invoice_id, invoice_num, pdf_path FROM invoice_history "
        "WHERE LOWER(vendor_name) = LOWER(?) AND project_co = ? AND invoice_date = ? "
        "AND ABS(amount_usd - ?) < 0.005 AND COALESCE(status, 'active') = 'active' "
        "ORDER BY invoice_id LIMIT 1",
        (vendor_name, project_co, invoice_date, amount_usd),
    ).fetchone()


def duplicate_is_same_bill(conn, dup, invoice_num, sha):
    """Is a probable_duplicate hit the SAME bill (skip) or only a look-alike
    (import it, and still raise the issue)?

    project_co is the LLC, and one LLC has many sites: twelve same-day $150
    per-site invoices agree on vendor, LLC, date and amount and are twelve
    bills. So agreement on those four suppresses the import only when nothing
    tells the two apart — an invoice number is missing on either side, or the
    numbers are equal — or when the file is byte-identical to the one behind
    the stored row (the BLE case: one PDF at two Drive paths, read as #4778
    and #500566). Two different numbers on different content are distinct.
    """
    theirs = (dup["invoice_num"] or "").strip()
    mine = (invoice_num or "").strip()
    if not theirs or not mine or theirs.lower() == mine.lower():
        return True
    if not sha:
        return False
    return conn.execute(
        "SELECT 1 FROM invoice_scan_log WHERE content_sha256 = ? "
        "AND (invoice_id = ? OR file_key = ?)",
        (sha, dup["invoice_id"], dup["pdf_path"]),
    ).fetchone() is not None


def _log_scan(conn, file_key, outcome, sha, vendor_name, invoice_id=None, detail=None):
    """Record that a PDF was looked at, so it is extracted once, not weekly."""
    conn.execute(
        "INSERT INTO invoice_scan_log "
        "(file_key, content_sha256, vendor_name, outcome, invoice_id, detail) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (file_key) DO UPDATE SET content_sha256 = EXCLUDED.content_sha256, "
        "outcome = EXCLUDED.outcome, invoice_id = EXCLUDED.invoice_id, "
        "detail = EXCLUDED.detail, scanned_at = NOW()",
        (file_key, sha, vendor_name, outcome, invoice_id, detail),
    )


def _sync_issue(conn, file_key, issue):
    """Keep invoice_issues in step with the scan: upsert an open row for a
    flagged file, resolve the row once the file comes out clean."""
    if issue:
        conn.execute(
            "INSERT INTO invoice_issues "
            "(file_key, folder, filename, project, project_co, vendor_name, invoice_date, "
            " amount_usd, cost_type, issue_types, action, llm_suggestion, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open') "
            "ON CONFLICT (file_key) DO UPDATE SET invoice_date = EXCLUDED.invoice_date, "
            "amount_usd = EXCLUDED.amount_usd, cost_type = EXCLUDED.cost_type, "
            "issue_types = EXCLUDED.issue_types, action = EXCLUDED.action, "
            "llm_suggestion = EXCLUDED.llm_suggestion, status = 'open', "
            "last_seen = NOW(), resolved_at = NULL",
            (file_key, issue["folder"], issue["filename"], issue["project"], issue["llc"],
             issue["vendor"], issue["invoice_date"], issue["amount_usd"], issue["cost_type"],
             ",".join(issue["issue_types"]), issue["action"], issue["llm_suggestion"]),
        )
    else:
        conn.execute(
            "UPDATE invoice_issues SET status = 'resolved', resolved_at = NOW() "
            "WHERE file_key = ? AND status = 'open'", (file_key,))


def _process_file(conn, config, store, cost_types, since_year, dry_run, export_excel,
                  manual_amounts, stats, issues, all_records, zero_amt_files,
                  folder_name, project_part, vendor_part, project_co, file):
    """Process ONE PDF. Runs inside its own SAVEPOINT (see scan_new_invoices)."""
    filename = file["name"]
    try:
        mtime_dt = datetime.fromisoformat(
            file["modified"].replace("Z", "+00:00")
        ).replace(tzinfo=None)
    except (ValueError, AttributeError):
        mtime_dt = datetime.now()
    if mtime_dt.year < since_year:
        return

    stats["found"] += 1

    # Skip if already handled (unless export mode). A stored row that is still
    # $0 or "Unknown" is NOT final: it is re-extracted (the first extraction
    # used to stand for ever, so a $0 row was skipped every week).
    reextract = None
    if not export_excel:
        existing = conn.execute(
            "SELECT invoice_id, amount_usd, cost_type FROM invoice_history WHERE pdf_path = ?",
            (file["path"],)
        ).fetchone()
        if existing:
            if _is_complete(existing):
                stats["skipped_existing"] += 1
                return
            reextract = existing
        elif conn.execute("SELECT 1 FROM invoice_scan_log WHERE file_key = ?",
                          (file["path"],)).fetchone():
            stats["skipped_existing"] += 1
            return

    # Skip QBO-covered vendors to avoid double-counting.
    # Reads from both module constant and vendor_type_map
    # where cost_type is Insurance or Preventative Maintenance
    # from a QBO-sourced vendor.
    vendor_lc = vendor_part.lower()
    vendor_type_map = config["paths"].get("vendor_type_map", {})
    qbo_covered_from_config = [
        frag for frag, ct in vendor_type_map.items()
        if ct in ("Insurance", "Preventative Maintenance")
    ]
    all_qbo_covered = QBO_COVERED_VENDORS + qbo_covered_from_config
    # A vendor whose payments QBO now supplies (any classified payee — see
    # core/om_qbo_payees.py) is QBO-sourced too: its PDFs would double-count.
    if (any(kw in vendor_lc for kw in all_qbo_covered)
            or any(same_pdf_vendor(vendor_part, v, pdf_vendor_aliases(config))
                   for v in qbo_sourced_vendors(conn))):
        stats["skipped_qbo_covered"] += 1
        if dry_run or export_excel:
            print(f"  [QBO-SKIP] {folder_name}/{filename}")
        return

    # --- Extract fields: LLM vision primary, regex fallback ---
    mtime_date = mtime_dt
    # Download to local temp path for PyMuPDF/LLM (GDrive: temp copy; Local: real path)
    tmp_path = store.download_to_temp(file["path"])
    sha = _file_sha256(tmp_path)
    if reextract is None and not (dry_run or export_excel):
        twin = conn.execute(
            "SELECT file_key FROM invoice_scan_log WHERE content_sha256 = ? AND file_key <> ?",
            (sha, file["path"])).fetchone()
        if twin:
            # Byte-identical to a PDF already processed: no second extraction.
            _release_tmp(tmp_path)
            _log_scan(conn, file["path"], "duplicate_file", sha, vendor_part,
                      detail=f"identical content to {twin['file_key']}")
            stats["skipped_existing"] += 1
            return
    llm_result = _extract_with_llm(
        str(tmp_path), vendor_part, cost_types, config
    )
    llm_used = llm_result is not None

    if llm_used:
        invoice_date = llm_result["invoice_date"] or mtime_date.strftime("%Y-%m-%d")
        invoice_num  = llm_result["invoice_num"]
        amount_usd   = llm_result["amount_usd"]
        llm_conf     = llm_result["confidence"]
    else:
        # Regex fallback (Gemini unavailable)
        text         = _pdf_text_fitz(str(tmp_path)) or ""
        invoice_date = _regex_extract_date(text) or mtime_date.strftime("%Y-%m-%d")
        invoice_num  = _regex_extract_invoice_num(text)
        amount_usd   = _regex_extract_amount(text)
        llm_conf     = None

    invoice_year = int(invoice_date[:4])

    # --- Cost type classification ---
    # Always try keyword match first (fast, deterministic).
    # Use Gemini suggestion as fallback if keywords return nothing.
    pdf_text_for_kw = _pdf_text_fitz(str(tmp_path), max_pages=1) if not llm_used else ""
    # Release temp file once all PDF reads are done
    _release_tmp(tmp_path)
    cost_type = _classify_keywords(vendor_part, pdf_text_for_kw, config)
    llm_suggest = None

    if not cost_type:
        if llm_used and llm_result.get("cost_type"):
            cost_type   = llm_result["cost_type"]
            llm_suggest = f"{cost_type} (confidence: {llm_conf}%)"
        elif llm_used:
            llm_ct, llm_conf2 = _classify_llm(vendor_part, "", cost_types, config)
            llm_suggest = f"{llm_ct} (confidence: {llm_conf2}%)"
            cost_type   = llm_ct if llm_conf2 >= LLM_CONFIDENCE_THRESHOLD else "Unknown"
        else:
            cost_type = "Unknown"

    # --- Manual amount override (for scanned/image PDFs) ---
    manual_used = False
    if filename in manual_amounts:
        override = manual_amounts[filename]
        if override.get("amount_usd", 0) > 0:
            amount_usd  = float(override["amount_usd"])
            manual_used = True
        if override.get("invoice_num") and not invoice_num:
            invoice_num = str(override["invoice_num"])

    # --- QBO cross-reference for $0 amounts ---
    qbo_amt_used = False
    if amount_usd == 0.0:
        qbo_amt = _crossref_qbo_amount(conn, vendor_part, invoice_date)
        if qbo_amt:
            amount_usd   = qbo_amt
            qbo_amt_used = True

    # Track files still at $0 after all attempts (need manual entry)
    if amount_usd == 0.0:
        zero_amt_files.append(filename)

    # Same bill under another number / another file? (see probable_duplicate)
    already = None
    if invoice_num and reextract is None:
        # The early skip keys on pdf_path, which goes stale whenever a PDF is
        # renamed in Drive. Re-check the business key (the UNIQUE columns) so a
        # renamed file is recognised as already-known, not re-imported weekly.
        already = conn.execute(
            "SELECT invoice_id, pdf_path FROM invoice_history "
            "WHERE vendor_name = ? AND invoice_num = ? AND invoice_date = ?",
            (vendor_part, invoice_num, invoice_date),
        ).fetchone()
    dup = None
    if reextract is None and not already:
        dup = probable_duplicate(conn, vendor_part, project_co, invoice_date, amount_usd)
    # A look-alike with its own invoice number on different content is still
    # imported; the issue is raised either way (see duplicate_is_same_bill).
    dup_skip = bool(dup) and duplicate_is_same_bill(conn, dup, invoice_num, sha)

    # --- Classify issues ---
    issue_types = []
    if dup:
        issue_types.append("probable_duplicate")
    if cost_type == "Unknown":
        issue_types.append("unknown_cost_type")
    if amount_usd == 0.0:
        issue_types.append("zero_amount")
    no_inv_ok = config["paths"].get("no_invoice_num_ok", [])
    inv_num_expected = not any(kw in vendor_part.lower() for kw in no_inv_ok)
    if not invoice_num and inv_num_expected:
        issue_types.append("no_invoice_num")

    # Build notes field
    notes_parts = ["pdf_scan"]
    if llm_used:
        notes_parts.append(f"llm={llm_suggest or 'unavailable'}")
    if manual_used:
        notes_parts.append("amt_from_manual")
    if qbo_amt_used:
        notes_parts.append("amt_from_qbo")
    if not invoice_num:
        notes_parts.append("inv_num=n/a")

    record = {
        "project_co":      project_co,
        "project_short": project_part,
        "vendor_name":   vendor_part,
        "invoice_num":   invoice_num,
        "invoice_date":  invoice_date,
        "year":          invoice_year,
        "amount_usd":    amount_usd,
        "cost_type":     cost_type,
        "notes":         " | ".join(notes_parts),
        "source":        "pdf_scan",
        "pdf_path":      file["path"],
        # preview-only extras
        "_folder":       folder_name,
        "_filename":     filename,
        "_llm_suggest":  llm_suggest,
        "_issue_types":  issue_types,
    }

    # Print preview line
    flags = ""
    if "unknown_cost_type" in issue_types: flags += " [!]COST_TYPE"
    if "zero_amount"       in issue_types: flags += " [!]AMOUNT"
    if "no_invoice_num"    in issue_types: flags += " [!]INV#"
    if "probable_duplicate" in issue_types: flags += " [!]DUP"
    print(
        f"  {'[DRY]' if (dry_run or export_excel) else '[OK] ':6s} "
        f"{project_part[:18]:18s} | {vendor_part[:20]:20s} | "
        f"${amount_usd:>9,.2f} | {cost_type:28s} | {invoice_date}"
        + (f"  {flags}" if flags else "")
    )

    all_records.append(record)

    issue = None
    if issue_types:
        issue = {
            "folder":       folder_name,
            "filename":     filename,
            "project":      project_part,
            "llc":          project_co,
            "vendor":       vendor_part,
            "invoice_date": invoice_date,
            "amount_usd":   amount_usd,
            "cost_type":    cost_type,
            "issue_types":  issue_types,
            "llm_suggestion": llm_suggest,
            "action":       _issue_action(issue_types, dup, imported=not dup_skip),
        }
        issues.append(issue)
        stats["flagged"] += 1

    persist = not (dry_run or export_excel)

    # --- Re-extraction of a stored row that was $0 / Unknown ---
    if reextract is not None:
        if persist:
            new_amt = amount_usd if (reextract["amount_usd"] or 0) == 0 and amount_usd > 0 \
                else reextract["amount_usd"]
            new_ct = cost_type if (reextract["cost_type"] or "Unknown") == "Unknown" \
                and cost_type != "Unknown" else reextract["cost_type"]
            if new_amt != reextract["amount_usd"] or new_ct != reextract["cost_type"]:
                conn.execute(
                    "UPDATE invoice_history SET amount_usd = ?, cost_type = ?, "
                    "notes = COALESCE(notes, '') || ' | re-extracted' WHERE invoice_id = ?",
                    (new_amt, new_ct, reextract["invoice_id"]))
                stats["reextracted"] = stats.get("reextracted", 0) + 1
            _sync_issue(conn, file["path"], issue)
            _log_scan(conn, file["path"], "imported", sha, vendor_part,
                      invoice_id=reextract["invoice_id"], detail="re-extracted")
        return

    if already:
        stats["skipped_existing"] += 1
        if persist:
            _log_scan(conn, file["path"], "known_invoice", sha, vendor_part,
                      invoice_id=already["invoice_id"])
        return

    if dup_skip:
        # Raise an issue instead of inserting a second row for the same bill.
        stats["skipped_existing"] += 1
        if persist:
            _sync_issue(conn, file["path"], issue)
            _log_scan(conn, file["path"], "probable_duplicate", sha, vendor_part,
                      invoice_id=dup["invoice_id"],
                      detail=f"same vendor/LLC/date/amount as invoice #{dup['invoice_num']}")
        return

    if not persist:
        stats["imported"] += 1
        return

    # --- Insert into DB (errors propagate to the file's SAVEPOINT) ---
    cur = conn.execute(
        """
        INSERT INTO invoice_history
            (project_co, project_short, vendor_name, invoice_num,
             invoice_date, year, amount_usd, cost_type, notes,
             source, pdf_path)
        VALUES
            (:project_co, :project_short, :vendor_name, :invoice_num,
             :invoice_date, :year, :amount_usd, :cost_type, :notes,
             :source, :pdf_path)
        ON CONFLICT(vendor_name, invoice_num, invoice_date) DO NOTHING
        """,
        record,
    )
    # rowcount is 0 when ON CONFLICT swallowed the write — counting those as
    # imports is what made "Imported: 1" appear every week.
    if getattr(cur, "rowcount", 1) == 0:
        stats["skipped_existing"] += 1
        _log_scan(conn, file["path"], "known_invoice", sha, vendor_part)
    else:
        stats["imported"] += 1
        row = conn.execute("SELECT invoice_id FROM invoice_history WHERE pdf_path = ?",
                           (file["path"],)).fetchone()
        _log_scan(conn, file["path"], "imported", sha, vendor_part,
                  invoice_id=row["invoice_id"] if row else None)
        _sync_issue(conn, file["path"], issue)


def _entity_aliases() -> dict[str, str]:
    """entities.json ``invoice_name_aliases`` as alias -> LLC (the name itself included)."""
    try:
        from core.config_loader import get_config
        ents = get_config("entities").get("entities", [])
    except Exception:
        return {}
    out = {}
    for e in ents if isinstance(ents, list) else ents.values():
        name = e.get("name") or e.get("legal_name")
        if not name:
            continue
        for alias in [name, *(e.get("invoice_name_aliases") or [])]:
            out.setdefault(alias, name)
    return out


def resolve_project_co(project_part: str, alias_map: dict[str, str]) -> str | None:
    """The LLC a folder's project part names, or None when no alias matches.

    Words are compared, not raw characters, so "MW2 DG" finds the alias
    "MW 2" (spacing and punctuation inside a name differ between folders),
    and the longest alias wins so "Pine Hollow Grange" beats "Pine Hollow".
    A plain case-insensitive substring match is kept as the fallback, which
    is what the scanner did before.
    """
    words = vendor_tokens(project_part)
    by_length = sorted(alias_map.items(), key=lambda kv: -len(kv[0]))
    for alias, llc in by_length:
        joined = "".join(vendor_tokens(alias))
        if joined and any("".join(words[i:j]) == joined
                          for i in range(len(words)) for j in range(i + 1, len(words) + 1)):
            return llc
    for alias, llc in by_length:
        if alias.lower() in project_part.lower():
            return llc
    return None


def scan_new_invoices(conn, config, site_map, store, since_year=2026,
                      dry_run=False, export_excel=False, health=None):
    """
    Walk Invoices/OM - * folders via storage provider and process new PDFs.

    Each PDF runs in its own SAVEPOINT and each folder commits, so one Drive or
    DB error costs one file, not the week's imports. Failures are recorded on
    ``health`` (a RunHealth) so the caller can exit 2 instead of 0.

    Returns list of issue dicts for email / JSON reporting.
    """
    if health is None:
        health = RunHealth("invoice-scan")
    prefix = config["paths"].get("invoice_folder_prefix", "OM - ")
    cost_types = config["paths"].get("cost_types", [])
    invoice_project_map = {**_entity_aliases(), **site_map.get("invoice_project_name_map", {})}
    unmapped_projects = set()

    if not store.exists("Invoices"):
        print("  (!) Invoices folder not found. Check config/storage.json backend and GDrive credentials.")
        health.degraded("Invoices folder not found (check storage backend and Drive credentials)")
        return []

    all_records    = []   # for Excel export
    issues         = []   # for email / JSON
    zero_amt_files = []   # filenames with $0 after all extraction (for manual_amounts stubs)
    stats          = {"found": 0, "skipped_existing": 0, "skipped_qbo_covered": 0,
                      "imported": 0, "flagged": 0, "reextracted": 0}

    manual_amounts = _load_manual_amounts()

    for folder in sorted(store.list_folders("Invoices"), key=lambda f: f["name"]):
        folder_name = folder["name"]
        if not folder_name.startswith(prefix):
            continue

        # Parse folder name → (project_part, vendor_part)
        # Expected: "OM - [Project] - [Vendor]"
        # Fallbacks:
        #   "OM - [Vendor]"                   → project=None, vendor=name
        #   "OM - Entity2 -DG [Vendor]"       → dash variant; normalise and retry
        remainder = folder_name[len(prefix):]

        # Normalise common dash variants before splitting:
        #   " -DG "  →  " - "  (e.g. "Entity2 -DG Clearview Solar")
        #   " -[A-Z]" preceded by a space → treat as " - "
        remainder_norm = re.sub(r'\s+-([A-Z])', r' - \1', remainder)

        parts = remainder_norm.split(" - ", 1)

        if len(parts) == 1:
            # No project separator at all → vendor-only folder
            # Check if it's a QBO-covered vendor (an insurer, etc.)
            vendor_only = parts[0].strip()
            vendor_lc   = vendor_only.lower()
            if any(kw in vendor_lc for kw in QBO_COVERED_VENDORS):
                # Already handled by QBO fetch — silently skip
                continue
            # Unknown project; proceed with what we have
            project_part = "Unknown"
            vendor_part  = vendor_only
            print(f"  [?] Vendor-only folder (no project): {folder_name} "
                  f"→ vendor={vendor_part}, project=Unknown")
        else:
            project_part = parts[0].strip()
            vendor_part  = parts[1].strip()

        # Resolve Project Co
        project_co = resolve_project_co(project_part, invoice_project_map)
        if project_co is None:
            # Unknown stays visible: the row keeps the folder's own name, and
            # the run says which folders need an alias.
            project_co = project_part
            if project_part != "Unknown":
                unmapped_projects.add(project_part)

        try:
            files = store.list_files(folder["path"], "*.pdf")
        except Exception as exc:
            health.fail(f"folder {folder_name!r}: could not list files ({type(exc).__name__}: {exc})")
            continue
        for file in sorted(files, key=lambda f: f["name"]):
            with per_item(conn, file["name"], health=health):
                _process_file(conn, config, store, cost_types, since_year, dry_run,
                              export_excel, manual_amounts, stats, issues, all_records,
                              zero_amt_files, folder_name, project_part, vendor_part,
                              project_co, file)

        # Commit per folder: one Drive/DB failure later in the week no longer
        # discards every import before it.
        if not (dry_run or export_excel):
            conn.commit()


    if not (dry_run or export_excel):
        conn.commit()

    # Write manual_amounts.json stubs for any $0 files not already in file
    if zero_amt_files:
        _write_manual_amounts_template(zero_amt_files)

    # Summary
    print(
        f"\n  Scan complete: {stats['found']} new PDFs found | "
        f"Imported: {stats['imported']} | "
        f"QBO-covered (skipped): {stats['skipped_qbo_covered']} | "
        f"Already in DB: {stats['skipped_existing']} | "
        f"Re-extracted: {stats['reextracted']} | "
        f"Flagged for review: {stats['flagged']}"
    )

    if unmapped_projects:
        print(f"  (!) Folder project name(s) matched no LLC alias, rows keep the folder's "
              f"name: {sorted(unmapped_projects)} — add them to ae-site-map.json "
              f"invoice_project_name_map or entities.json invoice_name_aliases")

    if export_excel and all_records:
        _dump_excel(all_records, config)

    return issues

def _issue_action(issue_types, dup=None, imported=False):
    """Return a human-readable action string for a set of issue types."""
    msgs = []
    if "probable_duplicate" in issue_types:
        which = f" #{dup['invoice_num']}" if dup and dup["invoice_num"] else ""
        if imported:
            msgs.append(f"Same vendor, LLC, date and amount as existing invoice{which} "
                        "but a different invoice number and different file — imported; "
                        "confirm these are separate bills (e.g. one per site)")
        else:
            msgs.append(f"Same vendor, LLC, date and amount as existing invoice{which} — "
                        "not imported; confirm whether this is a second copy of the same bill")
    if "unknown_cost_type" in issue_types:
        msgs.append("Classify cost type in Drive folder or update vendor-contacts.json")
    if "zero_amount"       in issue_types:
        msgs.append("Open PDF and confirm total amount, then re-run")
    if "no_invoice_num"    in issue_types:
        msgs.append("Invoice # not found in PDF (low priority)")
    return "; ".join(msgs)

# ---------------------------------------------------------------------------
# Issues JSON
# ---------------------------------------------------------------------------

def write_issues_json(issues, stats_summary):
    """Write data/invoice_issues_latest.json for 5_report.py to read."""
    data_dir  = os.path.join(PROJECT_ROOT, "data")
    os.makedirs(data_dir, exist_ok=True)
    out_path  = os.path.join(data_dir, "invoice_issues_latest.json")
    payload   = {
        "generated_at":  datetime.now().isoformat(),
        "scan_summary":  stats_summary,
        "issues":        issues,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    print(f"  Issues JSON → {out_path}")
    return out_path

# ---------------------------------------------------------------------------
# Excel export (preview / audit)
# ---------------------------------------------------------------------------

def _dump_excel(records, config):
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        print("  [X] openpyxl not installed — cannot export Excel.")
        return

    reports_dir = os.path.join(PROJECT_ROOT, config["paths"].get("reports_dir", "reports"))
    os.makedirs(reports_dir, exist_ok=True)
    out_path = os.path.join(
        reports_dir,
        f"invoice_scan_preview_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    )

    wb  = openpyxl.Workbook()
    ws  = wb.active
    ws.title = "2026 Invoice Scan Preview"

    thin  = Side(style="thin", color="BFBFBF")
    bdr   = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill  = PatternFill("solid", fgColor="1F4E79")
    hdr_font  = Font(bold=True, color="FFFFFF", size=11)
    fill_a    = PatternFill("solid", fgColor="FFFFFF")
    fill_b    = PatternFill("solid", fgColor="EBF3FB")
    fill_warn = PatternFill("solid", fgColor="FFE699")
    fill_zero = PatternFill("solid", fgColor="FCE4D6")
    fill_grey = PatternFill("solid", fgColor="F2F2F2")

    COLS = [
        ("Folder",         "_folder",       42),
        ("Filename",       "_filename",     34),
        ("Project",        "project_short", 20),
        ("LLC",            "project_co",      30),
        ("Vendor",         "vendor_name",   26),
        ("Invoice #",      "invoice_num",   16),
        ("Invoice Date",   "invoice_date",  14),
        ("Year",           "year",           8),
        ("Amount (USD)",   "amount_usd",    14),
        ("Cost Type",      "cost_type",     28),
        ("LLM Suggestion", "_llm_suggest",  36),
        ("Issues",         "_issue_str",    38),
        ("Notes",          "notes",         44),
    ]

    # Header row
    ws.row_dimensions[1].height = 26
    for ci, (label, _, width) in enumerate(COLS, 1):
        c = ws.cell(row=1, column=ci, value=label)
        c.font = hdr_font; c.fill = hdr_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = bdr
        ws.column_dimensions[get_column_letter(ci)].width = width

    unknown_ct = no_amt = 0

    for row_idx, rec in enumerate(records, 2):
        fill = fill_a if row_idx % 2 == 0 else fill_b
        issues = rec.get("_issue_types", [])
        rec["_issue_str"] = ", ".join(issues) if issues else ""
        row_flag = fill_warn if "unknown_cost_type" in issues else fill

        for ci, (_, key, _) in enumerate(COLS, 1):
            val  = rec.get(key)
            cell = ws.cell(row=row_idx, column=ci, value=val)
            cell.alignment = Alignment(vertical="center")
            cell.border    = bdr

            if key == "amount_usd":
                cell.number_format = '$#,##0.00'
                cell.fill = fill_zero if (val == 0) else row_flag
                if val == 0:
                    no_amt += 1
            elif key == "cost_type" and val == "Unknown":
                cell.fill = fill_warn
                unknown_ct += 1
            elif key == "invoice_num" and not val:
                cell.fill = fill_grey
            else:
                cell.fill = row_flag

    ws.freeze_panes = "A2"

    # Summary sheet
    ws2 = wb.create_sheet("Summary")
    ws2.column_dimensions["A"].width = 36
    ws2.column_dimensions["B"].width = 16
    rows = [
        ("Total PDFs previewed",            len(records)),
        ("QBO-covered vendors skipped",     "see console"),
        ("Cost type = Unknown",             unknown_ct),
        ("Amount = $0.00 (not parsed)",     no_amt),
        ("", ""),
        ("Legend", ""),
        ("Yellow row / cell",  "Cost type Unknown"),
        ("Orange cell",        "Amount = $0.00"),
        ("Grey cell",          "Invoice # not found"),
    ]
    for ri, (lbl, val) in enumerate(rows, 1):
        ws2.cell(row=ri, column=1, value=lbl).font = Font(bold=(val == ""))
        ws2.cell(row=ri, column=2, value=val)

    wb.save(out_path)
    print(f"\n  [Excel] Preview saved → {out_path}")
    print("  Yellow rows need manual cost_type classification before --import run.")

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description=f"{COMPANY_NAME} O&M -- weekly invoice scanner with LLM + QBO cross-reference"
    )
    parser.add_argument("--dry-run",      action="store_true",
                        help="Preview only — no DB writes, no issues JSON")
    parser.add_argument("--export-excel", action="store_true",
                        help="Dump all found PDFs to Excel preview — no DB writes")
    parser.add_argument("--since",        default=None,
                        help="Only process PDFs with mtime >= this year (default: 2026)")
    args = parser.parse_args()

    since_year = 2026
    if args.since:
        try:
            since_year = int(args.since[:4])
        except ValueError:
            print(f"[!] Invalid --since value: {args.since} — using 2026")

    print("=" * 60)
    print(f"  {COMPANY_NAME} O&M — Invoice Scanner")
    if args.dry_run:
        print("  (!)  DRY RUN — no DB writes")
    if args.export_excel:
        print("  (!)  EXPORT ONLY — no DB writes, Excel preview saved")
    print("=" * 60)

    config   = load_config()
    site_map = load_site_map()
    conn     = open_db()

    from core.config_loader import config_path as _cfg_path
    storage_config_path = str(_cfg_path("storage.json"))
    with open(storage_config_path, encoding="utf-8") as _f:
        storage_config = json.load(_f)
    store = get_storage_provider(storage_config)

    # Drive auth/scope failures (e.g. token-om missing the 'drive' scope) are
    # non-fatal for the weekly report: the orchestrator runs this step with
    # warn_on_fail=True. Catch them here so we exit cleanly with a clear message
    # instead of bubbling an HttpError traceback that flips the run to failure.
    from googleapiclient.errors import HttpError
    from google.auth.exceptions import GoogleAuthError

    health = RunHealth("invoice-scan")
    try:
        issues = scan_new_invoices(
            conn, config, site_map, store,
            since_year   = since_year,
            dry_run      = args.dry_run,
            export_excel = args.export_excel,
            health       = health,
        )

        if not (args.dry_run or args.export_excel):
            save_db(conn)

        # Write issues JSON (even on dry-run so report email can preview)
        stats = {
            "issues_count": len(issues),
            "dry_run":      args.dry_run,
            "export_only":  args.export_excel,
        }
        write_issues_json(issues, stats)

        if issues:
            print(f"\n  [!]  {len(issues)} invoice(s) need review -- see data/invoice_issues_latest.json")
        else:
            print("\n  [OK]  All invoices auto-classified -- no issues.")

    except (HttpError, GoogleAuthError) as e:
        print(
            "\n  [WARN] Google Drive not accessible — skipping invoice scan.\n"
            f"         {type(e).__name__}: {e}\n"
            "         If this is an 'insufficient authentication scopes' error, re-mint the\n"
            "         O&M token with Drive access: python modules/om-manager/scripts/setup-auth.py"
        )
        # Exit 0 here used to hide a scan that read nothing at all. The wrapper
        # still treats this step as non-fatal, but the report is now flagged.
        health.degraded(f"Google Drive not accessible: {type(e).__name__}: {e}")
    finally:
        conn.close()
    health.print_summary()
    return health.exit_code()

if __name__ == "__main__":
    sys.exit(main() or 0)