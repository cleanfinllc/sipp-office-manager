#!/usr/bin/env python3
"""
rename_statements.py -- Bank Statement Renamer
===============================================

Scans the staging folder for downloaded PDF bank statements, reads their
text content to identify the bank, entity, account number, and statement
period, then renames each file using the standard naming convention:

    <Bank>_BankStatement_<Entity>_<AccountNumber>_<Month>_<Year>.pdf

After renaming, moves each file to the account-specific statements_dir
defined in bank-config.json (no subdirectory is appended -- the config
path is the exact destination folder).

Usage:
    python rename_statements.py              # process all PDFs in staging_dir
    python rename_statements.py --dry-run   # preview without moving files
    python rename_statements.py --staging C:\\path\\to\\folder
"""
import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ── Try to import pdfplumber, install if missing ──────────────────────────────
try:
    import pdfplumber
except ImportError:
    import subprocess
    import sys
    print("Installing pdfplumber...")
    subprocess.run([sys.executable, "-m", "pip", "install", "pdfplumber",
                    "--break-system-packages", "--quiet"], check=True)
    import pdfplumber

# ── Load configuration ────────────────────────────────────────────────────────
SCRIPT_DIR  = Path(__file__).parent          # scripts/
PROJECT_DIR = SCRIPT_DIR.parent              # project root
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
CONFIG_PATH = module_config_path("bank-downloader", "bank-config.json")

with open(CONFIG_PATH, encoding="utf-8") as f:
    CONFIG = json.load(f)

STAGING_DIR = Path(CONFIG["paths"]["staging_dir"])

# Document-type token in the canonical filename. ocr-statement-names.py and
# migrate-statement-names.py import these so the three agree.
STATEMENT_LABEL        = "BankStatement"
LEGACY_STATEMENT_LABEL = "PaymentInvoice"   # pre-2026-10-21 filings

# Renamed statements are filed into Google Drive via the shared storage provider
# (config/storage.json → GDriveFileStore). The store is built lazily so dry-runs
# and imports don't require Drive credentials.
REPO_ROOT = PROJECT_DIR.parent.parent
sys.path.insert(0, str(REPO_ROOT))
_STORE = None

def _get_store():
    global _STORE
    if _STORE is None:
        from core.providers.storage.factory import get_storage_provider
        from core.config_loader import get_config
        _STORE = get_storage_provider(get_config("storage"))
    return _STORE

def _to_drive_rel(p: str) -> str:
    """Normalize a configured statements_dir into a Drive-relative folder path."""
    p = (p or "").replace("\\", "/")
    p = re.sub(r"^[A-Za-z]:/", "", p)   # strip a Windows drive letter if present
    return p.strip("/")

# ── Bank name (from config) → label used in filenames ────────────────────────
# Add one entry per bank defined in bank-config.json → banks[].name
# Key: exact bank name string from config; value: PascalCase label for filenames
BANK_LABELS = {
    # "CHANGE_ME Bank Name": "CHANGE_MEBankLabel",
    "CHANGE_ME": "CHANGE_ME",
}

# ── Entity full name → PascalCase label used in filenames ────────────────────
# Add one entry per entity defined in bank-config.json → accounts_to_download[].entity
# Format: "Full Entity Name": "PascalCaseLabel"
ENTITY_LABELS = {
    "CHANGE_ME":    "CHANGE_ME",
}

# ── Build ACCOUNT_MAP dynamically from bank-config.json ──────────────────────
#
# Structure: match_key → (bank_label, entity_label, acct_display, statements_dir)
#
# For accounts with a full number (acct), the full number is the match key.
# For masked accounts (acct_last4 / acct_display), the last-4 digits are the key.
# Longer keys are matched first so full account numbers beat partial ones.
#
def _build_account_map() -> dict:
    account_map = {}

    for bank_key, bank in CONFIG["banks"].items():
        bank_label = BANK_LABELS.get(bank["name"], bank["name"].replace(" ", "").replace("&", ""))

        for acct in bank["accounts_to_download"]:
            entity_label    = ENTITY_LABELS.get(acct["entity"], acct["entity"].replace(" ", "").replace("LLC", ""))
            statements_dir  = acct.get("statements_dir", "")
            acct_full       = acct.get("acct")
            acct_last4      = acct.get("acct_last4")
            acct_display    = acct.get("acct_display") or acct_full or acct_last4 or "NA"

            # Register full account number as primary key
            match_key = acct_full or acct_last4
            if match_key and match_key != "FILL_IN":
                account_map[match_key] = (bank_label, entity_label, acct_display, statements_dir)

            # Also register last-4 as a secondary key for accounts whose statements
            # mask the full number (e.g. NBKC shows "XXX3229" not "5553229").
            # account_from_declaration() sorts by key length descending, so the
            # full number still wins when both could match.
            if acct_full and len(acct_full) > 4:
                last4 = acct_full[-4:]
                if last4 not in account_map:   # don't overwrite a more-specific key
                    account_map[last4] = (bank_label, entity_label, acct_display, statements_dir)

    # ── Additional lease/loan accounts ───────────────────────────────────────
    # Add entries here for lease invoice PDFs (not checking statements) that
    # may land in staging. Format:
    #   "ACCOUNT_NUMBER": ("BankLabel", "EntityLabel", "AccountDisplay", "statements_dir"),
    # Leave statements_dir as "" if these should not be auto-filed.
    _extra_accounts = {
        # "CHANGE_ME_ACCT": ("CHANGE_ME_BankLabel", "CHANGE_ME_EntityLabel", "CHANGE_ME_ACCT", ""),
    }
    for k, v in _extra_accounts.items():
        if k not in account_map:
            account_map[k] = v

    return account_map

ACCOUNT_MAP = _build_account_map()

# ── Month name normalisation ──────────────────────────────────────────────────
_MONTH_NAMES = {
    "january": "January",   "february": "February", "march": "March",
    "april": "April",       "may": "May",            "june": "June",
    "july": "July",         "august": "August",      "september": "September",
    "october": "October",   "november": "November",  "december": "December",
    "jan": "January",  "feb": "February", "mar": "March",
    "apr": "April",    "jun": "June",     "jul": "July",
    "aug": "August",   "sep": "September","oct": "October",
    "nov": "November", "dec": "December",
}

def extract_text(pdf_path: Path) -> str:
    """Return all text from a PDF (empty string on failure)."""
    text = ""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                text += (page.extract_text() or "") + "\n"
    except Exception as exc:
        print(f"  ⚠  Could not read {pdf_path.name}: {exc}")
    return text

# ── Strict derivation — read DECLARATIONS, never MENTIONS ────────────────────
#
# Scanning the WHOLE document and taking any match is catastrophically wrong in
# production (OPEN_WORK item 6b, incident 2026-05-27 / 2026-08-07). A
# statement's transaction lines name OTHER accounts and OTHER entities:
#
#   "Other Debits  03/21/2024  Transfer To 201173285  $2,000.00"
#   "Electronic Credits  04/03/2026  PAYINVOICE BPCT LLC RMR* IV* ..."
#
# ACCOUNT_MAP carries bare 4-digit keys ('3285', '4848', '1111', …) matched as
# plain substrings, so `201173285` matched Maplewood's account on a Lakeside SD
# statement, and `PAYINVOICE BPCT LLC` made a Example Capital statement look like
# Bayport Port. The 2026-08-07 migration renamed ~25 statements with the
# wrong account or entity before this was caught, and was fully reverted.
#
# Both banks DECLARE the account holder and number in the header/address block
# and repeat them in every page header. So: read declarations, not mentions.

# Each alternative is a DECLARATION — a label the bank prints for the account
# this statement is about, repeated in page headers. Never a transaction line.
#   SunWest : "Account Number: XXXXXX4848"
#   F&M     : "Account Number Page 5550001222 1"
#   NBKC    : "Business Account-XXX3229"
_ACCT_DECL = re.compile(
    r"account\s+number\s*[:\s]\s*([X\d]{4,})"
    r"|account\s+number\s+page\s+(\d{6,})"
    r"|business\s+account\s*[-:\s]\s*([X\d]{4,})",
    re.IGNORECASE)

# "Account Holder: Example Capital LLC" — an explicit statement of the holder, which
# beats any frequency heuristic when the bank provides it.
_HOLDER_DECL = re.compile(r"account\s+holder\s*:\s*(.+)", re.IGNORECASE)


def declared_account(text: str) -> str | None:
    """The account number the statement DECLARES, not one it merely mentions.

    Returns the most frequently declared token (page headers repeat the real
    one), or None when the document declares none.
    """
    hits = [a or b or c for a, b, c in _ACCT_DECL.findall(text)]
    if not hits:
        return None
    return Counter(hits).most_common(1)[0][0]


def declared_holder(text: str) -> str | None:
    """The entity label from an explicit 'Account Holder:' line, if the bank
    prints one. Restricted to configured entity names — never a free-text grab."""
    for line in _HOLDER_DECL.findall(text):
        upper = line.strip().upper()
        for legal, label in _known_entities():
            if legal.upper() in upper:
                return label
    return None


def account_from_declaration(text: str):
    """(bank, entity, acct_display, statements_dir) resolved from the DECLARED
    account number only. Falls back to (None,…) so the caller can flag rather
    than guess."""
    decl = declared_account(text)
    if not decl:
        return None, None, None, None
    digits = re.sub(r"\D", "", decl)
    # Longest key first: a full account number must beat its own last-4.
    for key, value in sorted(ACCOUNT_MAP.items(), key=lambda x: -len(x[0])):
        kd = re.sub(r"\D", "", key)
        if not kd:
            continue
        if kd == digits or (len(kd) == 4 and digits.endswith(kd)):
            return value
    return None, None, None, None


def dominant_entity(text: str) -> str | None:
    """The project company named ON the statement, as a filename label.

    The entity used to come from ACCOUNT_MAP — i.e. from bank-config.json keyed
    on the account number. That made the filename depend on a config label
    rather than on the document, so when the configured name changed the same
    account and month produced two different filenames (four April-2026
    statements were filed as "PineHollowSolar" while the statement itself said
    PINE HOLLOW GRANGE SOLAR LLC). The document is the authority.

    An explicit 'Account Holder:' declaration wins outright; otherwise take the
    entity named most often — the holder repeats in every page header while a
    counterparty appears in one transaction line. Matching is restricted to
    configured entity names — never a free-text grab — so a stray capitalised
    line cannot invent a label. The parent company appears on every statement
    as "C/O EXAMPLE CAPITAL LLC", so it only wins when no project company is
    present (its own accounts).
    """
    declared = declared_holder(text)
    if declared:
        return declared
    upper = text.upper()
    counts: Counter = Counter()
    parent = _parent_company()
    for legal, label in _known_entities():
        n = upper.count(legal.upper())
        if n:
            counts[label] = n
            if parent and legal.strip().upper() == parent.upper():
                counts[label] = n - 0.5      # parent loses ties (it is the C/O)
    return counts.most_common(1)[0][0] if counts else None

def _known_entities() -> list[tuple[str, str]]:
    """[(legal_name, PascalCaseLabel)] for every configured project company,
    longest name first so "Pine Hollow Grange Solar LLC" is tested before
    a shorter name that is a prefix of it."""
    from core.config_loader import get_config
    names = set()
    ents = get_config("entities") or {}
    for e in (ents.get("entities") if isinstance(ents, dict) else ents) or []:
        n = (e.get("legal_name") or "").strip()
        if n and "CHANGE_ME" not in n:
            names.add(n)
    # Accounts may name an entity that predates entities.json.
    for bank in CONFIG["banks"].values():
        for a in bank.get("accounts_to_download", []):
            n = (a.get("entity") or "").strip()
            if n and "CHANGE_ME" not in n:
                names.add(n)
    return sorted(
        ((n, ENTITY_LABELS.get(n, n.replace(" ", "").replace("LLC", "")))
         for n in names),
        key=lambda x: -len(x[0]),
    )


def _parent_company() -> str:
    from core.config_loader import get_config
    return (get_config("company-profile") or {}).get("company_name", "").strip()


# Entity derivation is `dominant_entity()` — see the declaration block above.
# The old `entity_from_text()` matched ANY configured name anywhere in the
# document and returned the first hit, so a counterparty in a single
# transaction line (PAYINVOICE BPCT LLC) could name a whole statement. It is
# gone so it cannot be reintroduced by habit; the migration and the monthly
# job now share `dominant_entity()`.


def find_period(text: str) -> tuple:
    """
    Return (month_name, year_str) from the statement period, or (None, None).
    Tries several common bank statement date formats.
    """
    text_lower = text.lower()

    # "Statement Date Apr 30, 2026" — NBKC format
    m = re.search(
        r'statement\s+date\s+'
        r'(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*'
        r'\s+\d{1,2},\s+(\d{4})',
        text_lower
    )
    if m:
        return _MONTH_NAMES[m.group(1)], m.group(2)

    # "Ending Date 04/30/26" — NBKC fallback (2-digit year)
    m = re.search(r'ending\s+date\s+(\d{1,2})/(\d{1,2})/(\d{2,4})', text_lower)
    if m:
        end_month = int(m.group(1))
        end_year  = m.group(3)
        if len(end_year) == 2:
            end_year = "20" + end_year
        return datetime(int(end_year), end_month, 1).strftime("%B"), end_year

    # "Statement Ending MM/DD/YYYY" — SunWest Bank format
    m = re.search(r'statement\s+ending\s+(\d{1,2})/(\d{1,2})/(\d{4})', text_lower)
    if m:
        return datetime(int(m.group(3)), int(m.group(1)), 1).strftime("%B"), m.group(3)

    # "MM/DD/YY thru MM/DD/YY" — use the end date (F&M Bank format)
    m = re.search(
        r'(\d{1,2})/(\d{1,2})/(\d{2,4})\s+thru\s+(\d{1,2})/(\d{1,2})/(\d{2,4})',
        text_lower
    )
    if m:
        # Use the START date: F&M control-account cycles end on the 1st/2nd of the
        # NEXT month (e.g. "8/01/25 thru 9/1/25"), so the end-date month overshoots
        # by one. The start date is consistently the true statement month.
        start_month = int(m.group(1))
        start_year  = m.group(3)
        if len(start_year) == 2:
            start_year = "20" + start_year
        return datetime(int(start_year), start_month, 1).strftime("%B"), start_year

    # "December 2025" or "december 2025"
    m = re.search(
        r'\b(january|february|march|april|may|june|july|august'
        r'|september|october|november|december)\s+(\d{4})\b',
        text_lower
    )
    if m:
        return _MONTH_NAMES[m.group(1)], m.group(2)

    # "Dec 2025" abbreviations
    m = re.search(
        r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s+(\d{4})\b',
        text_lower
    )
    if m:
        return _MONTH_NAMES[m.group(1)], m.group(2)

    # "MM/DD/YYYY - MM/DD/YYYY" (use end date)
    m = re.search(
        r'\d{1,2}/\d{1,2}/\d{4}\s*[-–]\s*(\d{1,2})/\d{1,2}/(\d{4})',
        text_lower
    )
    if m:
        end_month_raw = int(m.group(1))
        end_year = m.group(2)
        return datetime(int(end_year), end_month_raw, 1).strftime("%B"), end_year

    return None, None

# Distinct from True/False so the summary can separate "already filed" (no
# action needed) from "skipped" (a human must rename it by hand).
ALREADY_FILED = "already_filed"

# A statement with the same name but different content — a re-issue, or an
# unverifiable duplicate. Never automatically treated as already filed; parked
# for a human decision.
REISSUED = "reissued"

_DRIVE_RETRIES = 3
_DRIVE_BACKOFF_S = (1.0, 3.0)


def _drive_call(what: str, fn, *args):
    """Run one storage call with retries for transient failures.

    Google Drive answers an occasional ``HttpError 500 "Internal Error"`` on a
    plain files.list; on 2026-10-21 one such answer, raised out of
    ``store.exists()``, aborted the whole filing batch after four of nine NBKC
    statements and left the rest in staging. The call is retried
    ``_DRIVE_RETRIES`` times with a short backoff; the last error propagates
    to the per-file handler in ``main()``, which keeps the batch going.
    """
    import time
    last: Exception | None = None
    for attempt in range(_DRIVE_RETRIES):
        try:
            return fn(*args)
        except Exception as exc:          # noqa: BLE001 — transport-level, retried
            last = exc
            if attempt + 1 < _DRIVE_RETRIES:
                wait = _DRIVE_BACKOFF_S[min(attempt, len(_DRIVE_BACKOFF_S) - 1)]
                print(f"    ⚠  Drive {what} failed ({str(exc)[:90]}) — retry {attempt + 2}/{_DRIVE_RETRIES} in {wait:.0f}s")
                time.sleep(wait)
    raise RuntimeError(f"Drive {what} failed after {_DRIVE_RETRIES} attempts: {last}") from last


def _text_hash(text: str) -> str:
    """sha256 of extracted text — the duplicate identity for statement PDFs.

    Bytes are useless for F&M (it re-renders the PDF on every download, so an
    identical statement has different bytes), and names cannot see content at
    all. Extracted text groups identical renders as one statement and separates
    genuinely different ones — the one-off cleanup used exactly this.
    """
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _revised_path(pdf_path: Path, review_dir: Path) -> Path:
    """The next non-colliding _revised path for a parked re-issue.

    A parked file is by construction *not* provably a duplicate, so it must
    never be overwritten — if a second re-issue lands, it becomes _revised_2,
    _revised_3, … The numbering is deliberately local rather than shared with a
    general-purpose "make this name unique" helper: routing statements through
    one of those is exactly what created the _2.._6 duplicates (DECISIONS
    2026-08-06 F6). The helper it was kept apart from, `safe_dest()`, was
    removed on 2026-08-10 once it was confirmed to have no callers at all.
    """
    candidate = review_dir / (pdf_path.stem + "_revised.pdf")
    if not candidate.exists():
        return candidate
    for i in range(2, 20):
        c = review_dir / (pdf_path.stem + f"_revised_{i}.pdf")
        if not c.exists():
            return c
    return candidate  # 19 collisions already — give up numbering, keep the name


def process_pdf(pdf_path: Path, dry_run: bool = False) -> bool:
    """
    Identify, rename, and move one PDF.
    Returns True on success, False if skipped.
    """
    print(f"\n📄  {pdf_path.name}")

    text = extract_text(pdf_path)
    if not text.strip():
        print("    ✗  No text extracted — is this a scanned image PDF?")
        return False

    # Read DECLARATIONS, never mentions. A transaction line naming another
    # account ('Transfer To 201173285' / 'TRANSFER TO DDA 3285') or another
    # entity ('PAYINVOICE BPCT LLC') must not name THIS statement — that is
    # what filed Maplewood's escrow $1.32M March-2025 statement under the
    # operating x3285 account for ten weeks (OPEN_WORK item 6b).
    bank, map_entity, acct_display, statements_dir = account_from_declaration(text)
    if not bank:
        print("    ✗  Could not match any DECLARED account number "
              "(Account Number: / Account Number Page / Business Account-).")
        print(f"       First 400 chars of text:\n       {text[:400]!r}")
        return False

    # The project company printed on the statement wins over the config label —
    # the document is the authority on whose account this is, and a config
    # rename must not silently change the filename for statements already filed.
    from_doc = dominant_entity(text)
    if from_doc and from_doc != map_entity:
        # The document disagrees with the account's configured entity — one of
        # the two readings is wrong, and renaming on a coin-flip is how a
        # Lakeside SD statement ended up carrying Maplewood's account number. Do
        # not silently guess: skip for a human review instead. A wrong name is
        # worse than no name.
        print(f"    ✗  Statement reads as '{from_doc}' but the declared account "
              f"{acct_display} is configured to '{map_entity}' — "
              f"skipped for human review.")
        return False
    if from_doc:
        entity = from_doc
    else:
        entity = map_entity
        print(f"    ⚠  No configured entity named on the statement — "
              f"using the config label {entity!r}.")

    if not statements_dir:
        print(f"    ✗  No statements_dir configured for {entity} / {acct_display}.")
        print("       Add it to accounts_to_download in bank-config.json.")
        return False

    month, year = find_period(text)
    if not month:
        print(f"    ✗  Could not identify statement period ({bank} / {entity}).")
        # Print first 800 chars so we can see what date format the PDF uses
        print("       First 800 chars of extracted text:")
        for line in text[:800].splitlines():
            if line.strip():
                print(f"         {line}")
        return False

    # These are bank statements and the name says so. Until 2026-10-21 the
    # label was "PaymentInvoice" — a leftover from the file-renamer's vendor
    # document types, misleading for a statement. The 567 filed copies were
    # relabelled by Drive file id the same day (report under
    # config/local/statement-migration/).
    new_name  = f"{bank}_{STATEMENT_LABEL}_{entity}_{acct_display}_{month}_{year}.pdf"
    drive_dir = _to_drive_rel(statements_dir)

    print(f"    ✓  {bank}  |  {entity}  |  {acct_display}  |  {month} {year}")

    if dry_run:
        print(f"    →  (dry-run) Drive: {drive_dir}/{new_name}")
        return True

    store    = _get_store()
    dest_rel = f"{drive_dir}/{new_name}"

    # The filename encodes bank + entity + account + month, so a file already
    # at this path is *usually* this statement. But the name alone cannot
    # distinguish "already filed" from "re-issued": F&M re-renders the PDF on
    # every download, so an identical statement has different bytes and the
    # identical name. The one-off cleanup proved the right comparison —
    # sha256(extracted_text) — grouping the six identical April renders as one
    # statement while correctly separating the March pair.
    #
    # This used to go through safe_dest(), a helper that appended _2, _3, … on
    # collision (removed 2026-08-10, no callers left). That is right for two
    # genuinely different documents, but a monthly job is
    # re-run routinely — after a partial failure, or to pick up a bank that was
    # skipped — and every re-run duplicated every statement already filed. Run
    # #1033 re-filed all five SunWest statements as ..._July_2026_2.pdf.
    legacy_rel = f"{drive_dir}/{bank}_{LEGACY_STATEMENT_LABEL}_{entity}_{acct_display}_{month}_{year}.pdf"
    existing_rel = dest_rel if _drive_call("exists", store.exists, dest_rel) else (
        legacy_rel if _drive_call("exists", store.exists, legacy_rel) else None)
    if existing_rel:
        existing_tmp = None
        existing_text = ""
        try:
            existing_tmp = _drive_call("download", store.download_to_temp, existing_rel)
            existing_text = extract_text(existing_tmp)
        except Exception as exc:
            # A transient Drive error must not abort the whole statement batch.
            # Treat the existing file as unreadable: park this download for a
            # human, same as a scanned image — a duplicate cannot be confirmed.
            print(f"    ⚠  Could not read existing {new_name}: {exc}")
        finally:
            if existing_tmp is not None:
                existing_tmp.unlink(missing_ok=True)

        if existing_text and _text_hash(existing_text) == _text_hash(text):
            print(f"    ⊘  already filed (identical text) — skipped: {existing_rel}")
            pdf_path.unlink()   # confirmed duplicate; nothing for a human to do
            return ALREADY_FILED

        # Same name, different text (or an unreadable existing file) → a
        # re-issue or an unprovable duplicate. Do NOT silently drop it: park it
        # in staging/_Reissued/ for a human, leaving the already-filed copy on
        # Drive untouched. Deleting a file whose duplicate cannot be confirmed
        # risks losing the only remaining copy.
        # _Reissued lives next to the source files (pdf_path.parent) so an
        # explicit --staging override is honoured, not just the config dir.
        review_dir = pdf_path.parent / "_Reissued"
        review_dir.mkdir(parents=True, exist_ok=True)
        revised = _revised_path(pdf_path, review_dir)
        pdf_path.replace(revised)
        print(f"    ⚠  RE-ISSUE? {pdf_path.name} differs from the filed "
              f"{new_name} — parked at {review_dir.name}/{revised.name} "
              f"for review; filed copy untouched.")
        return REISSUED

    print(f"    →  Drive: {dest_rel}")
    _drive_call("upload", store.write_bytes, dest_rel, pdf_path.read_bytes())
    pdf_path.unlink()   # remove from local staging after a successful upload

    return True

def main():
    parser = argparse.ArgumentParser(
        description="Rename and file bank statement PDFs."
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Preview renames without moving files"
    )
    parser.add_argument(
        "--month", type=int, default=None,
        help="Filter to a specific month (1-12)"
    )
    parser.add_argument(
        "--year", type=int, default=None,
        help="Filter to a specific year"
    )
    parser.add_argument(
        "--staging", metavar="DIR", default=None,
        help="Override staging folder (default: from bank-config.json)"
    )
    args = parser.parse_args()

    staging = Path(args.staging) if args.staging else STAGING_DIR
    pdfs = sorted(staging.glob("*.pdf"))
    if not pdfs:
        print(f"No PDFs found in {staging}")
        return 0

    print(f"Found {len(pdfs)} PDF(s) in {staging}")
    ok = skipped = duplicates = reissued = errors = 0
    for pdf in pdfs:
        print(f"\U0001F4C4  {pdf.name}")
        try:
            result = process_pdf(pdf, dry_run=args.dry_run)
        except Exception as exc:          # noqa: BLE001
            # One file's failure must not abort the batch: the file stays in
            # staging for a re-run (``run-monthly.py --rename-only``) and the
            # others still get filed. 2026-10-21: a transient Drive 500 on
            # file 5 of 9 used to take the remaining four down with it.
            print(f"    ✗  ERROR — left in staging: {str(exc)[:200]}")
            errors += 1
            continue
        if result is ALREADY_FILED:
            duplicates += 1
        elif result is REISSUED:
            reissued += 1
        elif result:
            ok += 1
        else:
            skipped += 1

    print("─" * 56)
    if args.dry_run:
        print(f"  DRY RUN: would rename {ok}, skip {skipped}")
    else:
        print(f"  ✓ Renamed & moved : {ok}")
        # Counted apart from `skipped`: a duplicate needs no human action, and
        # lumping the two together would print "rename them manually" for files
        # that are already correctly filed.
        print(f"  ⊘ Already filed    : {duplicates}")
        if reissued:
            # A re-issue is not a duplicate — it is a different document that
            # must not be silently discarded. It gets its own loud line.
            print(f"  ⚠ Re-issue held    : {reissued} "
                  f"(review at {staging / '_Reissued'})")
        print(f"  ✗ Skipped          : {skipped}")
        if skipped:
            print("  Skipped files remain in staging — rename them manually.")
        if errors:
            print(f"  ✗ Errors           : {errors} "
                  f"(left in staging — re-run: run-monthly.py --rename-only)")
    return _exit_code(errors, skipped)


EXIT_SKIPPED = 4


def _exit_code(errors: int, skipped: int) -> int:
    """1 = a file errored, 4 = ran but left files in staging it could not
    identify (a human must name them), 0 = everything filed. A file left in
    staging is later swept into ``_previous/`` by the next download run and
    never filed, so "skipped" must not read as success."""
    if errors:
        return 1
    if skipped:
        print(f"  Exit codes: 0 = all filed, {EXIT_SKIPPED} = ran but {skipped} file(s) "
              "could not be identified and need a human, 1 = crashed/errored.")
        return EXIT_SKIPPED
    return 0

if __name__ == "__main__":
    sys.exit(main())
