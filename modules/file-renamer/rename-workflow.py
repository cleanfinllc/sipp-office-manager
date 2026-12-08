#!/usr/bin/env python3
"""
PDF File Renaming Workflow
==========================
Renames PDF documents per the convention:

  <BillingParty>_<Type>_<BilledToParty>_<AccountNumber>_<Month>_<Year>.pdf

Types  : LeaseInvoice . PaymentInvoice . 1099
Month  : Full name (January ... December) or "Annual" for 1099 forms
Account: Full number, masked form (e.g. XXXXXX3376), or NA if absent

Usage
-----
  python rename_workflow.py                  # rename PDFs in current dir
  python rename_workflow.py /path/to/folder  # rename PDFs in given dir
  python rename_workflow.py --dry-run        # preview only, no changes

Requirements
------------
  pip install pdfplumber pytesseract pdf2image --break-system-packages
  apt install tesseract-ocr poppler-utils    # or brew install on macOS
"""
import argparse
import base64
import io
import os
import re
import sys
from datetime import datetime
from pathlib import Path

# Repo root on sys.path FIRST, before anything here imports from core.
#
# BaseAgent runs this script with cwd=modules/file-renamer, so the root is not
# on the path implicitly. This insert used to sit ~240 lines further down, next
# to the storage provider — fine for the imports below it, and silently wrong
# for the config-derived entity table above it, which raised
# "No module named 'core'" on every CLOUD run while passing every local test
# (pytest imports from the repo root, where cwd already resolves it).
_RENAMER_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_RENAMER_ROOT) not in sys.path:
    sys.path.insert(0, str(_RENAMER_ROOT))

from core import billing_parties  # noqa: E402 — needs _RENAMER_ROOT above
from core.prompts import render  # noqa: E402 — needs _RENAMER_ROOT above

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ── Optional imports (graceful degradation) ────────────────────────────────────
try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False

try:
    import pytesseract
    from pdf2image import convert_from_path
    HAS_OCR = True
except ImportError:
    HAS_OCR = False

try:
    import fitz  # PyMuPDF — renders scanned PDFs to images for the Gemini fallback
    HAS_FITZ = True
except ImportError:
    HAS_FITZ = False

# `.env.local` (GEMINI_API_KEY for the vision fallback) is loaded in the
# `__main__` block, never at import: an import-time load put every secret in
# the file — and DEPLOY_PROFILE=cloud — into the environment of whatever
# imported this module. In a whole-suite pytest run that was every test after
# test_billing_parties_config.py (measured 2026-11-30: the scheduler test then
# registered zero jobs). Pinned by tests/unit/test_billing_parties_config.py.

# ══════════════════════════════════════════════════════════════════════════════
# KNOWLEDGE BASE  (mirrors CLAUDE.md + memory/ files)
# ══════════════════════════════════════════════════════════════════════════════

# Billing parties — CONFIG-BACKED and self-extending. See core/billing_parties.
#
# This was a hardcoded dict, the same defect ENTITIES had: a tenant's bank and
# vendor list is business data and does not belong in Python. It escaped the
# 2026-07-28 open-source scrub only by luck, so it kept working while ENTITIES
# silently matched nothing.
#
# It also could not grow. An unrecognised biller falls through to the Gemini
# vision fallback, which answers correctly and then forgets — so every future
# document from that vendor pays for another call and can come back spelled
# differently (a Panel Polishers invoice returned account 1103 on one run and
# NA on the next). Billers the seed does not know are now recorded once, which
# is the same bargain qbo_class_aliases strikes: the model classifies a name,
# the answer is stored, and the arithmetic downstream stays deterministic.
BILLING_PARTIES = billing_parties.load()

# Billed-to entity → canonical filename token, DERIVED FROM CONFIG.
#
# This was a hardcoded dict, and the 2026-07-28 open-source scrub replaced the
# real names inside it with placeholders — "ENTITY1 SOLAR" for Riverton,
# "MAPELWOOD AV SOLAR" (scrubbed AND misspelled) for Maplewood — while Fairhaven
# was never listed at all. Pine Hollow, Crestline and Lakeside SD kept working
# only because the scrub happened to miss them, which is what made the damage
# look like three odd documents rather than a broken table. Every affected file
# was renamed to `..._Unknown_...` and reported success.
#
# It is the rule CLAUDE.md opens with: never hardcode company names in Python.
# `entities.json` already carries `invoice_name_aliases` for the QBO class
# mapper, which is exactly the list of spellings these documents use.
def _entity_token(legal_name: str) -> str:
    """Canonical filename token for an entity: legal name minus the corporate
    suffix, stripped to alphanumerics. 'Riverton Solar LLC' -> RivertonSolar."""
    n = re.sub(r"[,\.]", " ", legal_name)
    n = re.sub(r"\b(LLC|L\.L\.C|INC|CORP|CORPORATION|LP|LLP|LTD)\b", "", n, flags=re.I)
    return re.sub(r"[^A-Za-z0-9]", "", n)


# Tokens that must NOT change even though the derivation would produce
# something else. Renaming a token orphans every document already filed under
# the old one, so an established series outranks a tidier rule — the same
# reasoning as _SCHEDULE_NAME_OVERRIDES in infra/gcp/gcp_joblist.py.
#
# An override is TENANT DATA, so it lives on the entity in entities.json as
# ``filename_token`` and never here. It used to be a dict in this file keyed
# by entity id; the 2026-11-13 open-source scrub rewrote its real value to a
# synthetic one, and from then on the renamer filed that entity's documents
# under a token no earlier document carried — nothing failed, because the
# test compared the override with itself.


# Aliases too short or too generic to match on. A two-character token would
# match inside unrelated words even with a boundary check.
_MIN_ALIAS_LEN = 4


def _load_entities() -> tuple[dict, str, list]:
    """Build {token: [uppercase patterns]} from entities.json, plus the tenant's
    own company token.

    The parent company is returned SEPARATELY, not merged in, because it
    appears on the face of nearly every SPV document — the F&M lease statements
    carry "c/o Example Capital" in the remit-to block — so a flat lookup would
    resolve a Riverton statement to the parent. detect_entity only falls back to
    it when no project company matched. Same distinction as
    site_registry.entity_type: not every entity is a project company.
    """
    from core.config_loader import get_config

    raw = get_config("entities") or {}
    records = raw.get("entities", raw)
    items = records.items() if isinstance(records, dict) else [
        (r.get("id"), r) for r in records
    ]

    out: dict[str, list[str]] = {}
    for ent_id, rec in items:
        if not isinstance(rec, dict):
            continue
        legal = (rec.get("legal_name") or "").strip()
        if not legal:
            continue
        token = (rec.get("filename_token") or "").strip() or _entity_token(legal)
        if not token:
            continue
        pats = {legal, *(rec.get("invoice_name_aliases") or []), rec.get("short_name") or ""}
        cleaned = sorted(
            {re.sub(r"\s+", " ", p).strip().upper() for p in pats
             if p and len(str(p).strip()) >= _MIN_ALIAS_LEN},
            key=len, reverse=True,
        )
        if cleaned:
            out.setdefault(token, []).extend(cleaned)

    company = (get_config("company-profile") or {}).get("company_name") \
        or (get_config("tenant") or {}).get("company_name") or ""
    company = re.sub(r"\s+", " ", company).strip()
    parent_pats = sorted(
        {company.upper(), re.sub(r"\b(LLC|INC|CORP|LP|LTD)\b", "", company,
                                 flags=re.I).strip().upper()} - {""},
        key=len, reverse=True,
    )
    return out, _entity_token(company), parent_pats


# NOT wrapped in a try/except that degrades to {}.
#
# An empty table does not fail — it renames every document `..._Unknown_...`
# or hands the field to the Gemini fallback, and exits 0 with a supervisor
# grade of "success". That is exactly how the 2026-09-10 run mis-filed ten
# files: the loader raised "No module named 'core'", a blanket except turned it
# into one line of stdout, and the run reported 10 renamed / 3 already correct.
# Same lesson as core/monitoring/kpi_populator.py, deleted 2026-08-02 for
# swallowing its own exception and returning [] to six passing tests.
#
# If the entity table cannot be built, this script cannot do its job, and
# saying so at startup costs nothing.
ENTITIES, PARENT_ENTITY, PARENT_PATTERNS = _load_entities()

# Document type keyword → canonical type
DOC_TYPES = {
    "LeaseInvoice": [
        "SOLAR LEASE INVOICE",
        "LEASE BILLING DUE",
        "LEASE/LOAN ASSET",
        "PAYMENT AMOUNT DUE",   # Sunwest lease invoices
        "LOAN NUMBER",          # Sunwest lease invoices
    ],
    "1099": [
        "1099-MISC",
        "1099-NEC",
        "NONEMPLOYEE COMPENSATION",
        "MISCELLANEOUS INCOME",
        "FORM 1099",
    ],
    "PaymentInvoice": [
        # A plain vendor invoice. Without these it classified as Unknown, which
        # set hard_doc and handed the PERIOD to the vision fallback — and a
        # Panel Polishers bill dated 08/29/2026 says "cleaning done on July 29"
        # in its description, so the model answered July and overwrote a date
        # the regexes had already read correctly. Checked after LeaseInvoice, so
        # a lease statement (which also says "Invoice Number") is unaffected.
        "INVOICE NO",
        "INVOICE NO.",
        "INVOICE #",
        "INVOICE DATE",
        "BILL TO",
        "STATEMENT ENDING",
        "STATEMENT PERIOD",
        "BUSINESS CHECKING",
        "FREE BUSINESS CHECKING",
        "BUSINESS LOW COST CHECKING",
        "BUSINESS FORTRESS MONEY MARKET",
        "BANK CONTROL",
        "ACH DEBIT",
        "ACCOUNT SUMMARY",
        "BEGINNING BALANCE",
    ],
}

# Month number → name
MONTH_NAMES = {
    "01": "January",  "02": "February",  "03": "March",
    "04": "April",    "05": "May",        "06": "June",
    "07": "July",     "08": "August",     "09": "September",
    "10": "October",  "11": "November",   "12": "December",
}

# ══════════════════════════════════════════════════════════════════════════════
# TEXT EXTRACTION
# ══════════════════════════════════════════════════════════════════════════════

def extract_text(pdf_path: str) -> str:
    """
    Extract text from first two pages of a PDF.
    Tries pdfplumber first (fast, native text); falls back to Tesseract OCR
    for scanned / image-only PDFs.
    Returns uppercase text for consistent matching.
    """
    text = ""

    # Pass 1: native text via pdfplumber
    if HAS_PDFPLUMBER:
        try:
            with pdfplumber.open(pdf_path) as pdf:
                for page in pdf.pages[:2]:
                    t = page.extract_text()
                    if t:
                        text += t + "\n"
        except Exception:
            pass

    # Pass 2: OCR fallback for scanned PDFs
    if not text.strip() and HAS_OCR:
        try:
            images = convert_from_path(pdf_path, first_page=1, last_page=1, dpi=150)
            if images:
                text = pytesseract.image_to_string(images[0])
        except Exception:
            pass

    if not text.strip():
        print(f"    WARNING: could not extract text from {os.path.basename(pdf_path)}")

    return text.upper()

# ══════════════════════════════════════════════════════════════════════════════
# FIELD DETECTION
# ══════════════════════════════════════════════════════════════════════════════

def _best_match(text: str, lookup: dict) -> str:
    """Longest matching pattern wins; "Unknown" when none does.

    Two changes from the `p in text` / first-key-wins it replaces, for the same
    reasons detect_entity needed them:

    * `_matches` instead of `in`, so a name split across an OCR line break or
      padded with a doubled column gap still matches, and so a short token like
      "NBKC" cannot fire inside an unrelated word.
    * longest-wins instead of first-wins, because the patterns now come from
      config in whatever order the file lists them. Dict order silently decided
      ties before: "FM BANK" sitting above "FARMERS & MERCHANTS BANK" would
      claim a Farmers document.
    """
    best, best_len = "Unknown", 0
    for canonical, patterns in sorted(lookup.items()):
        for p in patterns:
            if len(p) > best_len and _matches(text, p):
                best, best_len = canonical, len(p)
    return best

def detect_billing_party(text: str) -> str:
    return _best_match(text, BILLING_PARTIES)

def _canonical_entity(raw: str) -> str:
    """Map a free-text entity name onto our canonical token, or "" if unknown.

    The bridge between what a model reads off the page and what this repo calls
    it. Runs the same config-derived lookup as detect_entity, so an entity's
    ``filename_token`` override applies to a Gemini answer exactly as it does to a
    regex hit.
    """
    raw = str(raw or "")
    got = detect_entity(raw.upper())
    if got != "Unknown":
        return got

    # Second pass, squashing everything but letters and digits.
    #
    # Only safe HERE. The input is a short entity NAME the model was asked for,
    # not a page of text, so a squashed comparison cannot pick up an incidental
    # phrase the way it would against a whole document. It catches the answers
    # that carry no separators at all — a company name run together with its
    # corporate suffix — which _matches must keep rejecting, since it requires
    # a real boundary between tokens.
    squash = lambda v: re.sub(r"[^A-Za-z0-9]", "", v).upper()  # noqa: E731
    needle = squash(raw)
    if not needle:
        return ""
    best, best_len = "", 0
    for canonical, patterns in sorted(ENTITIES.items()):
        for cand in (*patterns, canonical):
            c = squash(cand)
            if len(c) >= 6 and len(c) > best_len and c in needle:
                best, best_len = canonical, len(c)
    if best:
        return best
    for cand in (*PARENT_PATTERNS, PARENT_ENTITY):
        c = squash(cand)
        if len(c) >= 6 and c in needle:
            return PARENT_ENTITY
    return ""


def _matches(text: str, pattern: str) -> bool:
    """Word-boundary containment with a FLEXIBLE separator between tokens.

    Two independent requirements, both learned the hard way on 2026-09-10:

    `in` was enough while every pattern was a long distinctive phrase. Config
    aliases are not: "PR 1" as a substring matches "APR 1", i.e. April the 1st
    on any dated document. The leading \b refuses that, because A and P are
    both word characters so there is no boundary between them.

    And re.escape makes the SPACE inside a pattern literal, which is wrong for
    both of this function's inputs. OCR text wraps a company name across a line
    or doubles a space between columns; an LLM answering "what entity is this
    billed to" returns whatever punctuation it saw. "EXAMPLE CAPITAL" therefore
    failed against the same name doubled-spaced or hyphenated — so a legal
    invoice billed to the parent came out with the model's raw words
    pascal-cased (suffix and all) instead of the canonical token, and the same
    miss is the reason Riverton, Maplewood and Fairhaven fell through to Gemini
    rather than matching the config table outright.

    Tokens must still appear in order, adjacent, separated by at least one
    non-alphanumeric — so this stays much tighter than a bag-of-words match.
    """
    tokens = [re.escape(t) for t in re.split(r"[^A-Za-z0-9]+", pattern) if t]
    if not tokens:
        return False
    return re.search(r"\b" + r"[^A-Za-z0-9]+".join(tokens) + r"\b", text) is not None


def detect_entity(text: str) -> str:
    """Resolve the billed-to entity: longest matching alias wins, project
    companies outrank the parent.

    Longest-wins replaces first-wins because the patterns now come from config
    in arbitrary order, and dict order silently decided ties before — a short
    alias on an early entity beat the exact legal name of a later one.

    The parent company is a FALLBACK, never a competitor. A "c/o <parent>" line
    sits in the remit-to block of every lease statement, so a flat lookup
    resolves an SPV's invoice to the parent whenever the parent's pattern
    happens to be the longer of the two.
    """
    best = _best_match(text, ENTITIES)
    if best != "Unknown":
        return best
    for pat in PARENT_PATTERNS:
        if _matches(text, pat):
            return PARENT_ENTITY
    return "Unknown"

def detect_type(text: str) -> str:
    """
    Detect document type.
    Prefers 1099 > LeaseInvoice > PaymentInvoice to avoid misclassification:
    a Sunwest lease invoice also mentions 'ACCOUNT' but is clearly a lease.
    """
    # Check 1099 first (very specific keywords)
    for p in DOC_TYPES["1099"]:
        if p in text:
            return "1099"

    # Then LeaseInvoice — 'SOLAR LEASE INVOICE' or 'LOAN NUMBER' + 'PAYMENT DUE DATE'
    for p in DOC_TYPES["LeaseInvoice"]:
        if p in text:
            # Extra guard: Sunwest bank statements also list loan numbers in
            # their account history — confirm it's an invoice by checking for
            # 'SOLAR LEASE INVOICE' or the combination of LOAN NUMBER + PAYMENT DUE DATE
            if p in ("SOLAR LEASE INVOICE", "LEASE BILLING DUE", "LEASE/LOAN ASSET"):
                return "LeaseInvoice"
            if p == "LOAN NUMBER" and "PAYMENT DUE DATE" in text:
                return "LeaseInvoice"
            if p == "PAYMENT AMOUNT DUE" and "LOAN NUMBER" in text:
                return "LeaseInvoice"

    # Finally PaymentInvoice
    for p in DOC_TYPES["PaymentInvoice"]:
        if p in text:
            return "PaymentInvoice"

    return "Unknown"

def detect_account(text: str) -> str:
    """
    Extract the most relevant account/loan number from text.
    Priority: LOAN NUMBER (for lease invoices) > ACCOUNT NUMBER > masked patterns.
    """
    patterns = [
        # NUM\w* rather than the literal NUMBER: these arrive as scanned images
        # and Tesseract garbles the tail of the label. The August 2026 Sunwest
        # lease invoice reads "LOAN NUMEER: 60008" (B misread as E), so the
        # exact spelling found nothing and the file was filed `_NA_` while
        # every other month in the archive carries 60008. The anchor that
        # matters is "LOAN NUM…" followed by digits.
        r"LOAN\s+NUM\w*[:\s]+(\d{4,})",                   # Sunwest lease invoices
        r"ACCOUNT\s+NUM\w*[:\s]+((?:X+\d+|\d{6,}))",     # bank statements
        r"ACCOUNT\s+NUM\w*[:\s]+(XXXXXX\d{4})",           # masked Sunwest accounts
        r"XXX-(\d{7,})",                                   # FIF loan reference
        r"ACCOUNT\s+NUM\w*\s*\(SEE INSTRUCTIONS\)\s*(\d+)",# 1099 form field
        r"\bACCOUNT\s+#?\s*(\d{7,})\b",
        # A professional-services statement identifies the relationship by
        # CLIENT number, and carries several other numbers that are not it. The
        # Harlow Reed statement shows "Client No. 400123, Matter No. 0500789,
        # Invoice No. 2300456" and, in the remittance block, the FIRM'S OWN
        # bank "Account #: 010100055512". Ranked above the invoice fallback so
        # the identifier wins over the transaction.
        r"\b(?:CLIENT|CUSTOMER)\s*(?:NO\.?|NUM\w*|#)?\s*[:#]?\s*(\d{4,})\b",
        # LAST RESORT: a vendor invoice has no account, only its own number.
        # Ordered after every account/loan pattern on purpose — a lease
        # statement carries BOTH ("Invoice Number 2100777, Account Number
        # 5550012345") and the account is the one that identifies the
        # relationship. Without this a Panel Polishers bill fell through to
        # Gemini, which answered 1103 on one run and NA on the next.
        r"\bINVOICE\s*(?:NUMBER|NUM|NO\.?|#)?\s*[:#]?\s*(\d{3,})\b",
    ]
    for pattern in patterns:
        m = re.search(pattern, text)
        if m:
            return m.group(1).strip()
    return "NA"

def detect_month_year(text: str, doc_type: str) -> tuple:
    """
    Extract month name and 4-digit year from text.
    For 1099 documents returns ("Annual", year).
    """
    if doc_type == "1099":
        # Look for explicit calendar year statement
        m = re.search(r"(?:FOR\s+CALENDAR\s+YEAR|CALENDAR\s+YEAR|TAX\s+YEAR)[:\s]+(\d{4})", text)
        if m:
            return "Annual", m.group(1)
        # Fall back to any 4-digit year in range
        m = re.search(r"\b(20\d{2})\b", text)
        if m:
            return "Annual", m.group(1)
        return "Annual", "Unknown"

    # Date extraction patterns (ordered by reliability)
    date_patterns = [
        # "Statement Ending 12/31/2025" or "Statement Ending 01/30/2026"
        r"STATEMENT\s+ENDING\s+(\d{2})/(\d{2})/(\d{4})",
        # "Statement Date 02/09/2026"
        r"STATEMENT\s+DATE\s+(\d{1,2})/(\d{1,2})/(\d{4})",
        # "Invoice date: 08/29/2026" — ranked ABOVE the generic DATE pattern,
        # which happily matches the "DATE:" inside "Due date:". The convention
        # is the document's OWN date (see the F&M archive: a statement dated
        # 02/09/2026 with a 03/01/2026 due date is filed February), never the
        # due date and never the service period.
        r"INVOICE\s+DATE[:\s]+(\d{1,2})/(\d{1,2})/(\d{2,4})",
        # "DATE: 02/12/26" — Sunwest lease invoices. Negative lookbehind so it
        # cannot answer with the DUE date when no invoice/statement date was
        # found earlier.
        r"(?<!DUE )DATE[:\s]+(\d{2})/(\d{2})/(\d{2,4})",
        # "Statement Period 12/01/25 thru 12/31/25" — take end date
        r"THRU\s+(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})",
        r"THROUGH\s+(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})",
        # "01/26/2026" — generic MM/DD/YYYY
        r"\b(\d{2})/(\d{2})/(\d{4})\b",
        # "01/26/26" — MM/DD/YY
        r"\b(\d{2})/(\d{2})/(\d{2})\b",
    ]

    for pattern in date_patterns:
        m = re.search(pattern, text)
        if m:
            try:
                mm, dd, yy = m.group(1), m.group(2), m.group(3)
                year = ("20" + yy) if len(yy) == 2 else yy
                month_name = MONTH_NAMES.get(mm.zfill(2), mm)
                return month_name, year
            except Exception:
                continue

    return "Unknown", "Unknown"

# ══════════════════════════════════════════════════════════════════════════════
# FILENAME CONSTRUCTION
# ══════════════════════════════════════════════════════════════════════════════

def build_filename(billing_party: str, doc_type: str, entity: str,
                   account: str, month: str, year: str) -> str:
    return f"{billing_party}_{doc_type}_{entity}_{account}_{month}_{year}.pdf"

# ── Google Drive storage provider (config/storage.json → GDriveFileStore) ─────
# The renamer reads/renames PDFs in a Drive folder via the shared storage
# provider. Built lazily so imports/dry-runs don't require Drive credentials.
from core.email_subject import internal_subject  # _RENAMER_ROOT set at the top
_STORE = None

def _get_store():
    global _STORE
    if _STORE is None:
        import json
        from core.config_loader import config_path
        from core.providers.storage.factory import get_storage_provider
        # config_path resolves config/local/ first. Reading config/storage.json
        # directly picks up the tracked template, whose gdrive_base_folder is
        # "CHANGE_ME" — the name-based folder lookup then fails with a confusing
        # "folder 'CHANGE_ME' not found" instead of using the real tenant folder.
        with open(config_path("storage.json"), encoding="utf-8") as f:
            _STORE = get_storage_provider(json.load(f))
    return _STORE

def _get_default_staging_dir() -> str:
    """Read the renamer staging folder from the resolved storage config.

    Returns the tenant-specific staging folder from
    ``config/local/storage.json`` → ``paths.renamer_staging``, falling back to
    the tracked template default ('Staging'). This keeps tenant-specific folder
    names out of source code.
    """
    try:
        from core.config_loader import get_config
        cfg = get_config("storage")
        return cfg.get("paths", {}).get("renamer_staging", "Staging")
    except Exception:
        return "Staging"


def _to_drive_rel(p: str) -> str:
    """Normalize a folder argument into a Drive-relative path."""
    p = (p or "").replace("\\", "/")
    p = re.sub(r"^[A-Za-z]:/", "", p)   # strip a Windows drive letter if present
    return p.strip("/")

def _is_already_named(orig_name: str, new_name: str) -> bool:
    """True when ``orig_name`` is ``new_name`` or its collision-suffixed form.

    ``unique_name`` appends ``_1``, ``_2`` … when the target exists, so a file
    that was correctly renamed once is called ``X_1.pdf``. Comparing it to
    ``X.pdf`` by equality said "different", renamed it to ``X_2.pdf`` (because
    ``X_1`` exists — it is the file itself), and then back, on every run.
    """
    if orig_name == new_name:
        return True
    stem = new_name[:-4] if new_name.lower().endswith(".pdf") else new_name
    return re.fullmatch(re.escape(stem) + r"(_\d+)?\.pdf", orig_name, re.IGNORECASE) is not None


def unique_name(store, drive_dir: str, name: str) -> str:
    """Append _1, _2 … if name already exists in the Drive folder."""
    if not store.exists(f"{drive_dir}/{name}"):
        return name
    stem = name[:-4]  # strip .pdf
    for i in range(1, 100):
        candidate = f"{stem}_{i}.pdf"
        if not store.exists(f"{drive_dir}/{candidate}"):
            return candidate
    return name

# ══════════════════════════════════════════════════════════════════════════════
# MAIN PROCESSING
# ══════════════════════════════════════════════════════════════════════════════

def _pdf_pages_as_images(pdf_path: str, max_pages: int = 2, dpi: int = 150) -> list:
    """Render the first pages of a PDF to base64 PNGs (for Gemini vision).

    Uses PyMuPDF (fitz) — works on both native-text and scanned/image PDFs.
    """
    if not HAS_FITZ:
        return []
    try:
        doc = fitz.open(pdf_path)
        mat = fitz.Matrix(dpi / 72, dpi / 72)
        out = []
        for i in range(min(max_pages, doc.page_count)):
            pix = doc[i].get_pixmap(matrix=mat, colorspace=fitz.csRGB)
            out.append(base64.b64encode(pix.tobytes("png")).decode())
        doc.close()
        return out
    except Exception:
        return []


def _gemini_extract_fields(pdf_path: str) -> dict | None:
    """Gemini vision fallback for scanned / unrecognized PDFs.

    Renders the document to images and asks Gemini for the naming fields, reusing
    the same canonical vocabulary the regex detectors use so labels stay
    consistent. Returns a dict (billing_party, doc_type, entity, account, month,
    year) or None if Gemini is unavailable / fails.
    """
    images = _pdf_pages_as_images(pdf_path)
    if not images:
        return None
    try:
        from core.gemini_helper import call_gemini_with_images
    except Exception:
        return None

    known_parties  = ", ".join(sorted(BILLING_PARTIES.keys()))
    known_entities = ", ".join(sorted(ENTITIES.keys()))
    known_types    = ", ".join(sorted(DOC_TYPES.keys()))
    # The labelling instructions live in config/prompts/renamer_label_system.md;
    # the vocabularies and the parent company are config, filled in here.
    system = render(
        "renamer_label_system",
        known_parties=known_parties,
        known_types=known_types,
        known_entities=known_entities,
        parent_entity=PARENT_ENTITY,
    )
    try:
        res = call_gemini_with_images(system, render("renamer_label_user"), images)
    except Exception:
        return None
    return res if isinstance(res, dict) else None


def process_file(store, drive_dir: str, file_entry: dict, dry_run: bool = False) -> dict:
    """OCR a PDF from Drive, determine its fields, and rename it in place."""
    import tempfile
    src_path  = file_entry["path"]
    orig_name = file_entry["name"]

    tmp = store.download_to_temp(src_path)
    try:
        text = extract_text(str(tmp))

        billing_party = detect_billing_party(text)
        entity        = detect_entity(text)
        doc_type      = detect_type(text)
        account       = detect_account(text)
        month, year   = detect_month_year(text, doc_type)

        # Gemini vision fallback: read the document and fill ONLY the missing
        # fields, keeping every value the detectors already resolved.
        #
        # The trigger is ANY unresolved field, not just biller-or-type. It used
        # to be the latter two alone, which meant a document whose biller and
        # type both resolved never got a second look — so the F&M Riverton lease
        # statements were filed as `..._Unknown_...` on 2026-09-09 with
        # "Riverton Solar, LLC" printed plainly in their remit-to block, and
        # an insurance invoice was filed `..._Unknown_Unknown.pdf` because
        # no date pattern matched. The cost is one call per document that would
        # otherwise carry an Unknown in its NAME, which is the cheaper mistake.
        # Whether the REGEXES failed on the document itself, not merely on one
        # field. That is the signal the text is garbled (scanned/OCR'd), and it
        # is what licenses trusting Gemini's date over ours below.
        hard_doc = billing_party == "Unknown" or doc_type == "Unknown"

        # The parent company counts as unresolved here, not as an answer.
        #
        # Every SPV document carries a "c/o <parent>" line in its remit-to
        # block, so the parent is what detect_entity falls back to whenever the
        # SPV's own name is unmatchable — and on a SCAN it often is: Tesseract
        # renders "Lakeside SD Solar LLC" as "SSUNITED SD SOLAR LLC", which the
        # word-boundary check correctly refuses. Treating that as a resolved
        # entity would file an SPV lease invoice under the parent while looking
        # entirely successful. The merge below already knows this (it lets
        # Gemini overwrite a PARENT_ENTITY result); the trigger has to agree,
        # or the merge never runs.
        if ("Unknown" in (billing_party, doc_type, entity, month, year)
                or entity == PARENT_ENTITY):
            g = _gemini_extract_fields(str(tmp))
            if g:
                def _ok(v):
                    v = str(v or "").strip()
                    return v if v.lower() not in ("", "na", "n/a", "unknown", "none", "null") else ""

                def _pascal(v):
                    return re.sub(r"[^A-Za-z0-9]", "", v) or "Unknown"

                if billing_party == "Unknown" and _ok(g.get("billing_party")):
                    raw_biller = _ok(g["billing_party"])
                    billing_party = _pascal(raw_biller)
                    # Record it so the next document from this vendor matches
                    # in code. Without this the model re-answers every time and
                    # may not answer the same way twice.
                    try:
                        token = billing_parties.learn(raw_biller, BILLING_PARTIES)
                        if token:
                            BILLING_PARTIES.setdefault(token, [])
                            pat = raw_biller.upper()
                            if pat not in BILLING_PARTIES[token]:
                                BILLING_PARTIES[token].append(pat)
                            billing_party = token
                    except Exception as exc:
                        # Never fail a run over the write-back — but say so.
                        # A silent failure here repeats forever and costs a
                        # Gemini call every time (§"a run that loses the
                        # credential PASSES").
                        print(f"    WARNING: could not record billing party "
                              f"{raw_biller!r}: {exc}")
                if doc_type == "Unknown" and g.get("doc_type") in DOC_TYPES:
                    doc_type = g["doc_type"]
                # Gemini's entity is RESOLVED BACK through the config table,
                # never pascal-cased straight into the filename.
                #
                # A free-text answer does not know our token convention: the
                # 2026-09-10 run wrote RivertonSolarLLC, LakesideSdSolarLLC,
                # PineHollowGrangeSolarLLC and even
                # PineHollowWaterMutualSolarLLC (the model transposed two words)
                # for entities whose canonical tokens are RivertonSolar,
                # LakesideSDSolar and PineHollowSolar. Worse, it silently defeated
                # each entity's filename_token, which exists precisely to keep a
                # filed series stable. Gemini is good at READING the name off a
                # scanned page; it has no idea what we call it.
                if entity in ("Unknown", PARENT_ENTITY) and _ok(g.get("entity")):
                    raw_ent = _ok(g["entity"])
                    entity = _canonical_entity(raw_ent) or _pascal(raw_ent)
                if account in ("NA", "", "Unknown") and _ok(g.get("account")):
                    account = re.sub(r"\D", "", _ok(g["account"])) or account
                # Gemini's date is preferred ONLY on a document whose regexes
                # failed outright — the original rationale, which is about
                # garbled OCR text, not about one absent field.
                #
                # This override used to be unconditional. That was inert while
                # the fallback fired only on an unresolved biller/type, and
                # became destructive the moment the trigger widened to any
                # missing field: a document with a perfectly good date now
                # entered the fallback for some OTHER gap and had its date
                # replaced. On 2026-09-10 that moved a Cedar County property-tax bill
                # and a Panel Polishers invoice from July to August, and the
                # answers are not even stable — the same PDF returned account
                # 1103 on one run and NA on the next.
                _MONTHS = {"January", "February", "March", "April", "May", "June",
                           "July", "August", "September", "October", "November", "December"}
                gm = _ok(g.get("month")).title()
                if gm in _MONTHS and (hard_doc or month == "Unknown"):
                    month = gm
                gy = _ok(g.get("year"))
                if re.fullmatch(r"\d{4}", gy) and (hard_doc or year == "Unknown"):
                    year = gy

        new_name = build_filename(billing_party, doc_type, entity, account, month, year)

        if all(v == "Unknown" for v in (billing_party, doc_type, entity, month, year)):
            # Empty OCR and no Gemini answer. `Unknown_Unknown_Unknown_..pdf`
            # carries no information and buries the original name — leave the
            # file where it is and report it for a human.
            new_name = orig_name
            status = "unresolved"
        elif _is_already_named(orig_name, new_name):
            new_name = orig_name
            status = "already correct"
        else:
            new_name = unique_name(store, drive_dir, new_name)
            if not dry_run:
                # Drive has no in-place rename: write the new name, drop the old.
                store.write_bytes(f"{drive_dir}/{new_name}", Path(tmp).read_bytes())
                store.delete(src_path)
            status = "dry-run" if dry_run else "renamed"
    finally:
        if str(tmp).startswith(tempfile.gettempdir()):
            Path(tmp).unlink(missing_ok=True)

    return {
        "original":      orig_name,
        "renamed":       new_name,
        "billing_party": billing_party,
        "type":          doc_type,
        "entity":        entity,
        "account":       account,
        "month":         month,
        "year":          year,
        "status":        status,
    }

def run(directory: str = ".", dry_run: bool = False):
    """Run the rename workflow on all PDFs in a Google Drive folder."""
    store = _get_store()
    drive_dir = _to_drive_rel(directory)
    files = sorted(
        [f for f in store.list_files(drive_dir, "*.pdf") if not f["name"].startswith(".")],
        key=lambda f: f["name"],
    )

    if not files:
        print(f"No PDF files found in: {drive_dir}")
        return []

    print("\nPDF Rename Workflow")
    print(f"Directory : {drive_dir} (Google Drive)")
    print(f"Files     : {len(files)}")
    if dry_run:
        print("Mode      : DRY RUN — no files will be changed")
    print("─" * 70)

    results, renamed_count, skip_count, unresolved_count = [], 0, 0, 0

    for file_entry in files:
        r = process_file(store, drive_dir, file_entry, dry_run=dry_run)
        results.append(r)

        if r["status"] == "already correct":
            skip_count += 1
            icon = "~"
        elif r["status"] == "unresolved":
            unresolved_count += 1
            icon = "✗"
        else:
            renamed_count += 1
            icon = "✓" if not dry_run else "→"

        print(f"\n  {icon}  {r['original']}")
        if r["status"] == "unresolved":
            print("     ✗ UNRESOLVED — nothing could be read from this document; "
                  "left unrenamed for a human")
        elif r["status"] != "already correct":
            print(f"     → {r['renamed']}")
        fields = f"     {r['billing_party']} | {r['type']} | {r['entity']} | acct:{r['account']} | {r['month']} {r['year']}"
        print(fields)

        # Warn on any Unknown fields
        unknowns = [k for k in ("billing_party", "type", "entity", "month", "year")
                    if r[k] == "Unknown"]
        if unknowns:
            print(f"     ⚠  Could not determine: {', '.join(unknowns)}")

    print("\n" + "─" * 70)
    action = "Would rename" if dry_run else "Renamed"
    print(f"{action}: {renamed_count}   Already correct: {skip_count}   "
          f"Unresolved: {unresolved_count}   Total: {len(results)}\n")
    return results

# ══════════════════════════════════════════════════════════════════════════════
# FILE LOGGING
# ══════════════════════════════════════════════════════════════════════════════

class _Tee(io.StringIO):
    """Write to console and a log buffer simultaneously."""
    def __init__(self, primary):
        super().__init__()
        self._primary = primary

    def write(self, s):
        super().write(s)
        self._primary.write(s)
        return len(s)

    def flush(self):
        super().flush()
        self._primary.flush()

def _setup_file_logging() -> tuple:
    """Set up file logging and return (log_dir, tee_buffer)."""
    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{datetime.now().strftime('%Y-%m-%d')}_rename.log"

    real_stdout = sys.stdout
    tee = _Tee(real_stdout)
    sys.stdout = tee
    return log_dir, tee, log_path

# ══════════════════════════════════════════════════════════════════════════════
# EMAIL SUMMARY
# ══════════════════════════════════════════════════════════════════════════════

def _send_summary_email(results: list, log_text: str, directory: str, dry_run: bool):
    """Send a Gmail summary email with rename results and run log."""
    try:
        REPO_ROOT = Path(__file__).resolve().parent.parent.parent
        sys.path.insert(0, str(REPO_ROOT))
        from core.config_loader import get_config
        _company = get_config("company-profile")

        company_name = _company.get("company_short", _company.get("company_name", "Office Manager"))
        from_email   = _company.get("admin_email", "")
        from core.mail_recipients import internal_report_to
        notify_email = internal_report_to(_company)

        if not from_email or not notify_email:
            print("Email skipped: admin_email not configured.")
            return

        # Routed through the shared provider so this honours the tenant.json
        # backend switch (Gmail or office365) instead of the raw get_email_client
        # pin (W9.4). Token lookup mirrors the old adapter: per-purpose token
        # then the shared credentials file.
        from core.providers.mail import get_mail_provider
        try:
            provider = get_mail_provider(purpose="file-renamer")
        except Exception as exc:
            print(f"Email skipped: mail auth failed ({exc})")
            return

        renamed = sum(1 for r in results if r["status"] == "renamed")
        skipped = sum(1 for r in results if r["status"] == "already correct")
        unresolved = sum(1 for r in results if r["status"] == "unresolved")
        would_rename = sum(1 for r in results if r["status"] == "dry-run")
        total = len(results)

        import html as html_lib
        log_escaped = html_lib.escape(log_text[:8000])

        rows_html = ""
        for r in results:
            icon = {"renamed": "✓", "dry-run": "→", "already correct": "~",
                    "unresolved": "✗"}.get(r["status"], "?")
            style = 'color:#22863a' if r['status'] == 'renamed' else 'color:#6a737d'
            rows_html += f"""<tr>
              <td style="padding:4px 8px;border-bottom:1px solid #e1e4e8;{style}">{icon}</td>
              <td style="padding:4px 8px;border-bottom:1px solid #e1e4e8;font-size:12px;font-family:monospace">{html_lib.escape(r['original'])}</td>
              <td style="padding:4px 8px;border-bottom:1px solid #e1e4e8;font-size:12px;font-family:monospace">{html_lib.escape(r['renamed'])}</td>
              <td style="padding:4px 8px;border-bottom:1px solid #e1e4e8;font-size:12px">{r['status']}</td>
            </tr>\n"""

        mode_label = "DRY RUN" if dry_run else "LIVE"
        now_str = datetime.now().strftime("%B %d, %Y at %I:%M %p")

        body_html = f"""<html><body style="font-family:-apple-system,Arial,sans-serif;color:#222;max-width:800px;margin:0 auto;padding:20px">
        <h2 style="color:#24292e">{company_name} — File Renamer Report</h2>
        <p>{now_str} &nbsp;|&nbsp; Mode: <b>{mode_label}</b> &nbsp;|&nbsp; Directory: <code>{html_lib.escape(directory)}</code></p>
        <p>Renamed: <b>{renamed}</b> | Would rename: <b>{would_rename}</b> | Already correct: <b>{skipped}</b> | Unresolved: <b>{unresolved}</b> | Total: <b>{total}</b></p>

        <table style="width:100%;border-collapse:collapse;border:1px solid #e1e4e8;font-size:13px">
          <thead><tr style="background:#f6f8fa">
            <th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e1e4e8;width:30px"></th>
            <th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e1e4e8">Original</th>
            <th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e1e4e8">Renamed</th>
            <th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e1e4e8;width:100px">Status</th>
          </tr></thead>
          <tbody>{rows_html}</tbody>
        </table>

        <h3 style="color:#444;margin-top:24px">Run Log</h3>
        <pre style="background:#f6f8fa;border:1px solid #e1e4e8;border-radius:6px;padding:12px;font-size:11px;white-space:pre-wrap;max-height:400px;overflow-y:auto">{log_escaped}</pre>

        <p style="color:#888;font-size:12px;margin-top:24px">{company_name} File Renamer</p>
        </body></html>"""

        subject = f"File Renamer — {renamed + would_rename} files — {datetime.now().strftime('%B %d, %Y')}"
        if dry_run:
            subject = "[DRY-RUN] " + subject
        subject = internal_subject(subject)

        # send_message applies internal_subject() (idempotent — subject already
        # prefixed above) and carries the HTML body structurally (W9.3).
        provider.send_message(
            to=notify_email,
            subject=subject,
            body="File Renamer report — see HTML.",
            html_body=body_html,
            from_addr=from_email,
        )
        print(f"Summary email sent to {notify_email}")

    except Exception as exc:
        print(f"WARNING: Email failed: {exc}")

# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

EXIT_NOTE = ("Exit codes: 0 = every file resolved, 2 = ran but at least one file "
             "could not be identified and was left unrenamed (review it), 1 = crashed.")


def exit_code_for(results: list) -> int:
    """2 when any file was left unresolved; the note is printed for the reviewer."""
    unresolved = [r for r in results if r.get("status") == "unresolved"]
    if unresolved:
        print(f"{len(unresolved)} file(s) UNRESOLVED: "
              + ", ".join(r["original"] for r in unresolved[:10]))
        print(EXIT_NOTE)
        return 2
    return 0


if __name__ == "__main__":
    # Lowest priority: a real environment (Cloud Run, compose) always wins.
    # core.env_local is the one .env.local reader (it unescapes compose `$$`).
    try:
        from core.env_local import apply_env_local
        apply_env_local()
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        description="Rename PDF documents per naming convention.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=None,
        help="Google Drive folder (relative to the tenant root) containing PDFs "
             "to rename (default: read from storage config paths.renamer_staging)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview renames without making any changes",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="Skip sending summary email",
    )
    args = parser.parse_args()

    log_dir, tee_buf, log_path = _setup_file_logging()
    print(f"Log: {log_path}")

    directory = args.directory or _get_default_staging_dir()
    results = run(directory, dry_run=args.dry_run)

    # Restore stdout and save log
    sys.stdout = tee_buf._primary
    log_text = tee_buf.getvalue()

    # Append to log file
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(log_text)

    # Send email
    if results and not args.no_email:
        _send_summary_email(results, log_text, _to_drive_rel(directory), args.dry_run)
    elif args.no_email:
        print("--no-email: skipping summary email.")

    sys.exit(exit_code_for(results))
