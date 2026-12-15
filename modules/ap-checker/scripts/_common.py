"""
_common.py - Shared helpers for the AP Checker pipeline.

Consolidates code that was previously duplicated across all 4 step scripts:
  - sys.path setup
  - safe filename sanitization
  - PDF text extraction (bytes or path)
  - storage provider initialization
  - matching threshold config loader
"""

import hashlib
import io
import json
import structlog
import os
import re
import sys
import tempfile

logger = structlog.get_logger(__name__)

# ── Path setup ────────────────────────────────────────────────────────────────
# Called by each step script at import time. Idempotent.

SCRIPTS_DIR  = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPTS_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))

def setup_paths() -> tuple[str, str, str]:
    """Insert SCRIPTS_DIR and REPO_ROOT into sys.path. Returns the 3 paths."""
    for p in (SCRIPTS_DIR, REPO_ROOT):
        if p not in sys.path:
            sys.path.insert(0, p)
    return SCRIPTS_DIR, PROJECT_ROOT, REPO_ROOT


def ap_config_path() -> str:
    """Resolve ap-config.json — local tenant copy first, in-module path as fallback.

    Every script here used to build this path itself, either by joining the
    module root to the filename or, worse, with a bare relative
    ``"ap-config.json"`` resolved against the caller's CWD. Neither exists: the
    real file lives in ``config/local/modules/ap-checker/``, so the whole
    pipeline died with FileNotFoundError on
    ``/app/modules/ap-checker/ap-config.json`` (run #949). One resolver, used by
    all of them, so the next script added here cannot get it wrong.
    """
    setup_paths()
    from core.config_loader import module_config_path
    return str(module_config_path("ap-checker", "ap-config.json"))


def vendor_map_path() -> str:
    """Resolve vendor-map.json — local tenant copy first, in-module as fallback.

    Steps 1 and 4 each built this with ``os.path.dirname(__file__) + "/.."``,
    which the ap-config.json fix did not touch because it is spelled
    differently. Step 4 then died with FileNotFoundError on
    ``.../scripts/../vendor-map.json`` and the closeout stage never ran (run
    #950), while the pipeline still exited 0.
    """
    setup_paths()
    from core.config_loader import module_config_path
    return str(module_config_path("ap-checker", "vendor-map.json"))

# Auto-run on import so callers can just `from _common import ...`
setup_paths()

# ── Invoice status sets (design decision D6) ──────────────────────────────────
#
# One definition of "which statuses are open / active / finished". These were
# hand-typed in a dozen SQL strings and each drifted on its own: the daily
# summary counted `status NOT IN ('filed')` as "Open AP" and so kept counting
# paid and deleted rows after the 2026-11-09 backfill introduced them, while
# the dashboard's Open list and step 1's duplicate guard each spelled a
# different list. A new status is now one edit here, and
# tests/unit/test_ap_status_sets.py fails if a SQL string spells a list by hand.
#
# OPEN + REVIEW + TERMINAL partition every status the table holds.

#: Payables a human or a pipeline step still has work to do on.
OPEN_STATUSES = ("fetched", "parsed", "pending_approval", "approved", "error")
#: Held for a person to promote or dismiss — never a payable until promoted.
REVIEW_STATUS = "review"
#: Anything still moving through the pipeline (open + review). Step 1's
#: duplicate guard and Inbox Triage's "tracked" test use this.
ACTIVE_STATUSES = OPEN_STATUSES + (REVIEW_STATUS,)
#: No further automatic work. `unrouted` waits on an admin vendor-map entry and
#: is listed here because nothing in the pipeline advances it on its own.
TERMINAL_STATUSES = ("filed", "paid", "dismissed", "deleted", "unrouted")
#: Rows that stand for a real, accepted invoice — what a later copy of the same
#: bill is compared against. Excludes errors, review items and anything a human
#: dismissed or deleted.
ACCEPTED_STATUSES = ("parsed", "pending_approval", "approved", "filed", "paid", "unrouted")
#: Rows Step 2 will (re)parse: new intake, and what Retry leaves behind.
PARSEABLE_STATUSES = ("fetched", "error")
#: Rows the Approve button accepts (`parsed` is the legacy pre-queue status).
APPROVABLE_STATUSES = ("pending_approval", "parsed")
#: Rows whose PDF sits in the Inbox waiting on a person (Inbox Triage's grouped
#: view); a filed or dismissed row's file is housekeeping, not a to-do.
TRIAGE_STATUSES = ("fetched", "review", "error")
#: Statuses the Dismiss button refuses: already settled/filed, or soft-deleted.
UNDISMISSABLE_STATUSES = ("filed", "paid", "deleted")
#: Documents a person (or the intake) set aside: what the filing audit re-reads
#: for real bills, and the only statuses its restore leaves.
SET_ASIDE_STATUSES = ("dismissed", "review")
#: Rows that have been through step 4 (or failed to place): what the filing
#: audit checks for scattered and misnamed folders.
FILED_STATUSES = ("filed", "paid", "unrouted")


def sql_in(statuses) -> str:
    """Render a status tuple as a SQL list literal: ``('a', 'b')``.

    Built only from the module constants above (never from request data), so
    interpolating it into a statement is safe; it exists so no query has to
    spell a status list by hand.
    """
    return "(" + ", ".join("'" + s.replace("'", "''") + "'" for s in statuses) + ")"


# ── Intake identity helpers ───────────────────────────────────────────────────

def content_sha256(data: bytes) -> str:
    """Hex SHA-256 of an attachment's bytes — the duplicate key for a document.

    Filename plus sender domain cannot tell a vendor's October ``Invoice.pdf``
    from their November ``Invoice.pdf``; the bytes can.
    """
    return hashlib.sha256(data or b"").hexdigest()


def normalize_received_at(value) -> str | None:
    """Email date -> ISO-8601 UTC string, or None when it cannot be read.

    ``email_received_at`` is a TEXT column and held both ``2026-03-31T01:42:33+00:00``
    (Gmail path) and ``Mon, 30 Mar 2026 18:42:33 -0700`` (header path); a
    ``::date`` cast over the mixed column failed in production on 2026-11-09.
    Unparseable input becomes None — a cast-safe NULL — never the raw string.
    """
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                dt = parsedate_to_datetime(text)
            except (TypeError, ValueError, IndexError):
                return None
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


_STREET_SUFFIX = (r"(?:st|street|ave|avenue|blvd|boulevard|rd|road|dr|drive|ln|lane|way|ct|court|"
                  r"pl|place|pkwy|parkway|hwy|highway|cir|circle|ter|terrace|trl|trail)")
# "1234 Mission St", "500 W Main St. Ste 4", "9 Oak Avenue, San Jose" — a street
# number, then words, then a street suffix that ENDS the name or is followed by
# a comma / unit. "100 Pine Street Plumbing" is a company and does not match.
_ADDRESS_RE = re.compile(
    rf"^\s*\d+[\w\-]*\s+(?:[NSEW]{{1,2}}\.?\s+)?[\w.'\- ]+?\s+{_STREET_SUFFIX}\b\.?"
    r"(?:\s*$|\s*,|\s+(?:suite|ste|unit|apt|floor|fl|bldg|building|#)\b)",
    re.IGNORECASE)
_POBOX_RE = re.compile(r"^\s*(?:p\.?\s*o\.?\s*box|post\s+office\s+box)\b", re.IGNORECASE)
_STATE_ZIP_RE = re.compile(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")
_PLACEHOLDER_NAMES = {"null", "none", "n/a", "na", "unknown", "vendor", "tbd", "-", "--"}


def validate_vendor_name(name) -> str | None:
    """The cleaned vendor name, or None when it is not plausibly a company.

    Gemini sometimes returns the first line it finds — a street address, a
    PO box, an email address — as the vendor. Step 2 used to overwrite step 1's
    sender-derived name with it unconditionally, and step 4 could then create a
    vendor FOLDER from it (production row 347 held a street address and was
    filed under a person's name). Callers keep the earlier name when this
    returns None.
    """
    if name is None:
        return None
    text = " ".join(str(name).split())
    if (len(text) < 2 or text.lower() in _PLACEHOLDER_NAMES
            or text.lower().startswith("unknown")):
        return None
    if "@" in text or text.lower().startswith(("http://", "https://", "www.")):
        return None
    if re.fullmatch(r"[\d\s\-.,#]+", text):
        return None
    if _ADDRESS_RE.match(text) or _POBOX_RE.match(text):
        return None
    if "," in text and _STATE_ZIP_RE.search(text):
        return None
    return text


def invoice_number_key(number) -> str:
    """Comparison key for an invoice number: casefolded, alphanumerics only
    (``INV-2500417`` / ``inv 2500417`` / ``#2500417`` differ only in dressing);
    a leading ``inv``/``invoice`` is dropped. The SQL in find_duplicate applies
    the same two steps."""
    key = re.sub(r"[^a-z0-9]", "", str(number or "").lower())
    return re.sub(r"^(?:invoice|inv)", "", key) or key


def _known_date(value):
    """A ``date`` when the value is readably one, else None (= unknown)."""
    if value is None:
        return None
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return (value.year, value.month, value.day)
    from datetime import datetime as _dt
    text = str(value).strip()
    for candidate, fmt in ((text[:10], "%Y-%m-%d"), (text, "%m/%d/%Y"), (text, "%m/%d/%y")):
        try:
            d = _dt.strptime(candidate, fmt)
            return (d.year, d.month, d.day)
        except ValueError:
            continue
    return None


def find_duplicate(conn, vendor, invoice_number, amount, exclude_id=None,
                   invoice_date=None):
    """The earlier accepted invoice this one repeats, or None.

    Two rows whose invoice dates are BOTH known and DIFFERENT are not
    duplicates: a recurring fixed-amount bill often prints an account or
    contract number where the invoice number goes, so vendor + number + amount
    agree every month. An unknown date on either side rules nothing out.

    Same vendor (legal-suffix and case insensitive), same invoice number, and an
    amount that agrees (a differing amount is a revision, not a duplicate; an
    unknown amount on either side does not rule a match out). Production held
    duplicate pairs for Acme Pest #2500417, Sunward and five Fine Finish
    invoices (2026-11-09) because nothing compared invoices after parse.
    Returns the lowest-id match as a dict.
    """
    num_key = invoice_number_key(invoice_number)
    vendor_key = normalize_vendor_key(vendor)
    if not num_key or not vendor_key:
        return None
    rows = conn.execute(
        "SELECT id, vendor_name, invoice_number, invoice_date, amount_due, status, "
        "gmail_message_id FROM invoices "
        f"WHERE status IN {sql_in(ACCEPTED_STATUSES)} AND id <> ? "
        "  AND regexp_replace(regexp_replace(lower(COALESCE(invoice_number, '')), "
        "      '[^a-z0-9]', '', 'g'), '^(invoice|inv)', '') = ? "
        "ORDER BY id",
        (exclude_id if exclude_id is not None else 0, num_key),
    ).fetchall()
    mine = _known_date(invoice_date)
    for r in rows:
        row = dict(r)
        if normalize_vendor_key(row.get("vendor_name")) != vendor_key:
            continue
        other = row.get("amount_due")
        if amount is not None and other is not None and abs(float(amount) - float(other)) > 0.005:
            continue
        theirs = _known_date(row.get("invoice_date"))
        if mine is not None and theirs is not None and mine != theirs:
            continue
        return row
    return None


def relocate_inbox_file(conn, store, src: str, dest_folder: str) -> str:
    """Move an inbox file AND keep ``invoices.inbox_path`` pointing at it.

    The dashboard's move, folder-rename and promote paths each moved the file in
    Drive and left the row's ``inbox_path`` at the old location, so Step 2 later
    failed with "file not found" and Inbox Triage showed the row as missing.
    One function does both; the caller commits.
    """
    new_path = store.move(src, dest_folder)
    if not new_path:
        new_path = f"{dest_folder.rstrip('/')}/{os.path.basename(src)}"
    conn.execute("UPDATE invoices SET inbox_path = ? WHERE inbox_path = ?", (new_path, src))
    return new_path


# ── Filesystem helpers ────────────────────────────────────────────────────────

_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*]')

def safe_filename(name: str) -> str:
    """Replace filesystem-unsafe characters with underscores."""
    return _UNSAFE_FILENAME_RE.sub("_", name)

# ── PDF text extraction ───────────────────────────────────────────────────────

def extract_pdf_text(source, max_pages: int = 10, max_chars: int | None = None) -> str:
    """Extract text from a PDF. `source` may be bytes, a file path, or a Path.

    Returns empty string on any failure (missing file, corrupt PDF, no extractable text).
    """
    import pdfplumber

    try:
        if isinstance(source, (bytes, bytearray)):
            handle = pdfplumber.open(io.BytesIO(source))
        else:
            path = str(source)
            if not os.path.exists(path):
                logger.error("PDF not found: %s", path)
                return ""
            handle = pdfplumber.open(path)

        with handle as pdf:
            parts = []
            for page in pdf.pages[:max_pages]:
                parts.append(page.extract_text() or "")
                if max_chars and sum(len(p) for p in parts) >= max_chars:
                    break
            text = "\n".join(parts).strip()

        return text[:max_chars] if max_chars else text
    except Exception as exc:
        logger.warning("pdfplumber failed: %s", exc)
        return ""

# ── Storage provider ─────────────────────────────────────────────────────────

def get_or_default_store(store=None):
    """Return the given storage provider, or build one from config/storage.json."""
    if store is not None:
        return store
    from core.providers.storage.factory import get_storage_provider
    from core.config_loader import config_path as _cfg_path
    storage_cfg_path = str(_cfg_path("storage.json"))
    with open(storage_cfg_path) as f:
        storage_cfg = json.load(f)
    return get_storage_provider(storage_cfg)

# ── Config helpers ───────────────────────────────────────────────────────────

# Defaults match what was previously hardcoded in step 4
_MATCHING_DEFAULTS = {
    "vendor_folder_confidence_threshold": 72,
    "filing_confidence_threshold": 85,
    "llm_min_confidence": 0.55,
    "use_rapidfuzz": True,
}

def load_matching_config(config: dict) -> dict:
    """Return matching thresholds with defaults filled in.

    Accepts the legacy `ollama_min_confidence` key for backwards compatibility.
    """
    cfg = dict(_MATCHING_DEFAULTS)
    raw = (config or {}).get("matching", {}) or {}
    cfg.update({k: v for k, v in raw.items() if v is not None})
    # Backwards compat: ollama_min_confidence -> llm_min_confidence
    if "ollama_min_confidence" in raw and "llm_min_confidence" not in raw:
        cfg["llm_min_confidence"] = raw["ollama_min_confidence"]
    return cfg

# ── Tempfile cleanup ─────────────────────────────────────────────────────────

def cleanup_tempfile(path) -> None:
    """Delete `path` if it lives in the system temp dir. Silent on failure."""
    if not path:
        return
    p = str(path)
    if os.path.normcase(p).startswith(os.path.normcase(tempfile.gettempdir())):
        try:
            os.unlink(p)
        except OSError:
            pass

# ── AI Vendor Identifier ────────────────────────────────────────────────────

# The instructions are tracked config: config/prompts/ap_vendor_id_{system,user}.md.

def identify_vendor_for_intake(
    sender: str,
    subject: str,
    pdf_text: str = "",
    vendor_map: dict | None = None,
) -> tuple[str, float]:
    """Use Gemini to identify the vendor from email metadata + optional PDF text.

    Falls back to domain-based extraction if Gemini is unavailable.

    Args:
        sender: Email From header (e.g., "John <billing@heliodyne.com>")
        subject: Email Subject header
        pdf_text: Optional first-page text from PDF attachment
        vendor_map: Optional vendor map for context (keys are known vendor names)

    Returns:
        (vendor_name, confidence) tuple. confidence is 0.0-1.0.
    """
    from core.gemini_helper import call_gemini_json
    from core.prompts import render

    # Build vendor context if map provided
    vendor_list = ""
    if vendor_map:
        names = sorted(set(v.title() for v in vendor_map.keys() if v and not v.startswith("change_me")))
        vendor_list = "\n".join(f"  - {n}" for n in names[:30])

    user = render("ap_vendor_id_user", sender=sender, subject=subject,
                  pdf_text=(pdf_text or "")[:1000], vendor_list=vendor_list)

    result = call_gemini_json(render("ap_vendor_id_system"), user, retries=1)

    if result and result.get("vendor"):
        vendor = str(result["vendor"]).strip()
        confidence = float(result.get("confidence", 0.7))
        if vendor.lower() != "null" and len(vendor) >= 3:
            return vendor, confidence

    # Fallback: extract domain from sender
    m = re.search(r"@([\w.-]+)", sender)
    if m:
        domain = m.group(1).split(".")[0]
        name = re.sub(r"[^A-Za-z0-9 ]", "", domain).strip().title()
        if len(name) >= 3:
            return name, 0.3

    return "Unknown", 0.0

# ── Vendor folder matching ──────────────────────────────────────────────────
#
# The Inbox vendor folders are a curated, deduplicated set. Filing must MATCH one
# of them, never invent a new one: creating a folder from whatever name the
# extractor returned is how "Heliodyne", "Heliodyne Inc" and "HELIODYNE" ended up
# side by side. Anything we cannot confidently place goes to _Review.

REVIEW_FOLDER    = "_Review"
TRASH_FOLDER     = "_Trash"
UNMATCHED_FOLDER = "_Unmatched"   # unmatched-vendor INVOICES (step 1, Part E3)
UNROUTED_FOLDER  = "_Unrouted"    # step 4's last-resort filing bucket
# Control folders are never VENDOR folders. A control folder missing from this
# set is offered to Gemini and to the dashboard's suggest-vendor as a vendor to
# route an invoice to — which is what _Unmatched did when Part E3 created it.
_SPECIAL_FOLDERS = {REVIEW_FOLDER, TRASH_FOLDER, UNMATCHED_FOLDER, UNROUTED_FOLDER}

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(inc|llc|l\.l\.c|corp|corporation|co|ltd|limited|company|lp|llp|plc)\b\.?",
    re.IGNORECASE,
)

# The instructions are tracked config:
# config/prompts/ap_vendor_folder_match_{system,user}.md.


def normalize_vendor_key(name: str) -> str:
    """Comparison key: casefolded, de-suffixed, punctuation-free."""
    if not name:
        return ""
    out = _LEGAL_SUFFIX_RE.sub(" ", str(name))
    out = re.sub(r"\(.*?\)", " ", out)          # drop "(pest control)" style hints
    out = re.sub(r"[^a-z0-9 ]+", " ", out.lower())
    return " ".join(out.split())


def list_vendor_folders(store, inbox_root: str, exclude=()) -> list[str]:
    """Existing vendor folder names, excluding the control folders.

    `exclude` adds tenant-configured control-folder names (e.g. a renamed
    `paths.unmatched_folder`) to the built-in _SPECIAL_FOLDERS.
    """
    try:
        names = [f["name"] for f in store.list_folders(inbox_root)]
    except Exception as exc:
        logger.warning("Could not list vendor folders under %s: %s", inbox_root, exc)
        return []
    special = _SPECIAL_FOLDERS | {e for e in exclude if e}
    return sorted(n for n in names if n not in special)


def match_vendor_folder(
    store,
    inbox_root: str,
    vendor: str,
    subject: str = "",
    pdf_text: str = "",
    min_confidence: float = 0.75,
    folders: list[str] | None = None,
    fallback: str = REVIEW_FOLDER,
) -> tuple[str, float, str]:
    """Pick the existing inbox folder for `vendor`.

    Returns (folder_name, confidence, reason). Falls back to `fallback`
    (REVIEW_FOLDER by default) — never to a new folder — so the curated set stays
    deduplicated. Step 1 passes `_Unmatched` for INVOICES so a "please pay"
    document and a "please ignore" document do not share one folder.
    """
    if folders is None:
        folders = list_vendor_folders(store, inbox_root)
    if not folders:
        return fallback, 0.0, "no vendor folders found"

    # 1. Deterministic match first — free, and immune to model drift.
    key = normalize_vendor_key(vendor)
    if key:
        by_key = {}
        for f in folders:
            by_key.setdefault(normalize_vendor_key(f), f)
        if key in by_key:
            return by_key[key], 1.0, "exact match after normalization"

    # 2. Ask Gemini to choose from the list.
    from core.gemini_helper import call_gemini_json
    from core.prompts import render

    listing = "\n".join(f"  - {f}" for f in folders)
    user = render("ap_vendor_folder_match_user", vendor=vendor, subject=subject,
                  pdf_text=(pdf_text or "")[:800], folder_list=listing)

    result = call_gemini_json(render("ap_vendor_folder_match_system"), user, retries=1) or {}
    choice = (result.get("folder") or "").strip()
    confidence = float(result.get("confidence") or 0.0)
    reason = str(result.get("reason") or "")[:200]

    # 3. Never trust a name the model invented.
    if choice and choice not in folders:
        by_key = {normalize_vendor_key(f): f for f in folders}
        recovered = by_key.get(normalize_vendor_key(choice))
        if recovered:
            choice = recovered
        else:
            logger.warning("Gemini returned folder %r that is not in the inbox list", choice)
            return fallback, 0.0, f"model proposed unknown folder {choice!r}"

    if not choice or confidence < min_confidence:
        return fallback, confidence, reason or "no confident folder match"
    return choice, confidence, reason


# ── Inbox Reconciliation ────────────────────────────────────────────────────

def reconcile_inbox(store, inbox_root: str, conn, since_days: int = 90) -> dict:
    """Compare files in the Inbox folder tree with the invoices table.

    Returns {"inbox_only": [...], "db_only": [...], "matched": N]} where:
      - inbox_only: files on disk/drive not tracked in DB
      - db_only: DB records whose inbox_path file no longer exists (within window)
      - matched: count of records where both file and DB row exist

    since_days: only consider files modified within the last N days (default 90).
    Older files are assumed to be archived/processed and aren't worth scanning
    on every dashboard load. Pass since_days=0 to scan the full inbox history.

    Useful for detecting manually moved files, missed fetches, or orphaned DB rows.
    """
    from datetime import datetime, timedelta, timezone
    result = {"inbox_only": [], "db_only": [], "matched": 0, "since_days": since_days}

    cutoff_iso = None
    if since_days > 0:
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. List inbox files — no modified_after filter; Drive's modifiedTime reflects
    # content edits, not folder placement, so moved/copied files would be silently
    # excluded. The Inbox tree is small enough to scan fully on every request.
    try:
        inbox_files = set()
        for f in store.list_files(inbox_root, recursive=True):
            rel = f if isinstance(f, str) else f.get("path", f.get("name", ""))
            if rel.lower().endswith(".pdf") and "/_trash/" not in rel.lower():
                inbox_files.add(rel)
    except Exception as exc:
        logger.warning("reconcile_inbox: could not list files: %s", exc)
        return result

    # 2. Get ALL DB paths — no date cutoff so we can correctly classify every
    # Drive file regardless of when it was imported.
    try:
        rows = conn.execute(
            "SELECT id, inbox_path, vendor_name, status FROM invoices"
        ).fetchall()
    except Exception as exc:
        logger.warning("reconcile_inbox: could not query DB: %s", exc)
        conn.rollback()
        return result

    db_paths = {}
    for row in rows:
        path = row["inbox_path"]
        if path:
            db_paths[path] = dict(row)

    # 3. Compare — only hide a Drive file from inbox_only if it is actively in
    # the pipeline (fetched/review). Filed/dismissed files still sitting in the
    # Drive inbox are intentionally surfaced so users can manually clean them up.
    # Any status that means the invoice is still being worked on — hide from
    # inbox_only so it doesn't appear as "untracked". Only filed/dismissed/unrouted
    # (fully processed) surface in inbox_only so the user can clean up Drive.
    _ACTIVE_STATUSES = set(ACTIVE_STATUSES)
    matched_paths = set()
    for db_path, row_data in db_paths.items():
        if db_path in inbox_files:
            if row_data.get("status") in _ACTIVE_STATUSES:
                result["matched"] += 1
                matched_paths.add(db_path)
            # else: processed but still in Drive → falls through to inbox_only
        else:
            result["db_only"].append(row_data)

    for inbox_path in sorted(inbox_files):
        if inbox_path not in matched_paths:
            db_info = db_paths.get(inbox_path, {})
            result["inbox_only"].append({
                "path": inbox_path,
                "db_status": db_info.get("status"),  # None = genuinely untracked
            })

    logger.info(
        "Reconciliation: %d matched, %d inbox-only, %d db-only",
        result["matched"], len(result["inbox_only"]), len(result["db_only"]),
    )
    return result
