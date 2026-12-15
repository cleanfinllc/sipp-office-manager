"""
1_parse_alsoEnergy.py -- Parse AlsoEnergy alerts, daily brief, and CF Excel attachments.

Three email streams processed:
  A) AlsoEnergy real-time alerts  (label: AlsoEnergy Power Track, subject starts: Detected:)
  B) AlsoEnergy summary digest    (label: AlsoEnergy Power Track, subject contains: Stem PowerTrack)
  C) Daily performance brief  (inbox, subject prefix from config: monitoring.alsoenergy.daily_brief_subject_prefix)
  D) CF Excel attachment          (inbox, subject: Inverter Capacity Factors -)

Inserts/updates incident_tracker and cf_daily_summary. Logs every processed message to scan_log.

Usage:
  python scripts\\1_parse_alsoEnergy.py           # process today's emails
  python scripts\\1_parse_alsoEnergy.py --days 3  # look back 3 days
  python scripts\\1_parse_alsoEnergy.py --dry-run # parse only, no DB writes
"""

import asyncio
import sys
import os
import json
import re
import base64
import io
import argparse
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta
from html.parser import HTMLParser

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, PROJECT_ROOT)   # enables: from lib.ae_lib import ...

from core.config_loader import module_config_path
from core.inverter_names import normalize_inverter_name as _norm_inv_name
from core.incident_state import transition
from core.db_items import DELIVERED_STATUSES, deliver_once, per_item
from core.outbound_mail import outbound_settings
from core.run_health import RunHealth
from db.connection import get_connection

# Optional LLM helper. The file is ``llm-helper.py`` (hyphen), which ``import
# llm_helper`` can never find — that import always failed and every LLM tier
# below was silently dead. Loaded by path now; the loader logs which path is on.
from core.script_loader import try_load_script  # noqa: E402
_oh = try_load_script(os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm-helper.py"),
                      "llm_helper", what="O&M LLM helper")
_LLM_OK = _oh is not None

# An LLM tier that GUESSES AN IDENTITY (which site, which inverter's ticket) is
# off unless SIPP_OM_LLM_IDENTITY_TIERS=1. These tiers were dead code for the
# life of the project (the helper import could never resolve), so switching the
# import on also switched on, unmeasured, a model choosing which vendor a ticket
# dispatches to and which open ticket a new fault merges into. The deterministic
# tiers are unchanged; an unmatched name stays visibly unmatched.
_LLM_IDENTITY = _LLM_OK and os.environ.get("SIPP_OM_LLM_IDENTITY_TIERS", "") == "1"

# Optional AlsoEnergy API library -- graceful fallback ONLY when aiohttp is
# genuinely absent. lib/ae_lib is now a shim aliasing the client in baked
# core/ (bind-mounted modules/ + stale image = ModuleNotFoundError for the
# core module), and swallowing THAT into _AE_LIB_OK=False silently switched
# the run off the API path onto the email brief — a data-source change
# nothing reported. A missing core module must fail loudly instead.
try:
    from lib.ae_lib import fetch_hourly_cf, fetch_open_alerts
    from lib.ae_lib import SITE_NAMES as _SITE_NAMES
    from lib.cf_report_lib import compute_cf_daily_summary, classify_inverters, CF_NONPERFORMING, CF_UNDERPERFORM_RATIO
    _AE_LIB_OK = True
except ImportError as _ae_exc:
    if "aiohttp" not in str(_ae_exc):
        raise RuntimeError(
            "lib.ae_lib import failed for a reason other than a missing "
            "aiohttp — likely a stale container image that predates the "
            "core/providers/monitoring/alsoenergy_client.py move. Rebuild "
            "the dashboard AND scheduler images (both bake core/). "
            f"Original error: {_ae_exc}"
        ) from _ae_exc
    _AE_LIB_OK = False
    _SITE_NAMES = {}

# -- Run health ----------------------------------------------------------------
# One RunHealth for the process. Monitoring that is blind (credentials missing,
# alerts fetch failed, a date with neither API nor brief) used to print "(!)" and
# exit 0, so the scheduler and the reviewing LLM saw a healthy run. main() exits
# with HEALTH.exit_code() AFTER the commit, so what was ingested is kept.
HEALTH = RunHealth("om-parse")

# thresholds from om-config.json, set by main(); module code reads them through
# _threshold() so the lifecycle helpers stay callable from tests without a config.
_THRESHOLDS: dict = {}

def _threshold(name, default):
    try:
        return type(default)(_THRESHOLDS.get(name, default))
    except (TypeError, ValueError):
        return default

# -- Config --------------------------------------------------------------------

def load_config():
    with open(module_config_path("om-manager", "om-config.json"), encoding="utf-8") as f:
        return json.load(f)

def load_site_map():
    """Optional AlsoEnergy site alias map, local-first; {} when absent."""
    path = module_config_path("om-manager", "ae-site-map.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)

# -- DB helpers -- /tmp pattern for Windows mount compatibility -----------------

# Module-level flag: True once local_site_avg_pct column exists in incident_tracker
_SITE_AVG_COL_EXISTS: bool | None = None

def _check_site_avg_col(conn):
    """Check once whether local_site_avg_pct column exists in incident_tracker."""
    global _SITE_AVG_COL_EXISTS
    if _SITE_AVG_COL_EXISTS is None:
        try:
            row = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name='incident_tracker' AND column_name='local_site_avg_pct'"
            ).fetchone()
            _SITE_AVG_COL_EXISTS = row is not None
        except Exception:
            _SITE_AVG_COL_EXISTS = False
        if not _SITE_AVG_COL_EXISTS:
            print("  [NOTE] local_site_avg_pct column not yet in DB -- ALTER TABLE pending")
    return _SITE_AVG_COL_EXISTS

def open_db():
    return get_connection("om")

def save_db(conn):
    conn.commit()
    conn.close()

def already_processed(conn, source_id):
    """Return True only if this message was previously processed with a non-skipped result.
    Messages logged as 'skipped' (unknown format) are retried on subsequent runs so that
    newly-added parsers can pick them up without manual DB cleanup.
    """
    return conn.execute(
        "SELECT 1 FROM om_scan_log WHERE source_id=? AND result != 'skipped'", (source_id,)
    ).fetchone() is not None

def log_scan(conn, source_type, source_id, subject, result,
             incident_id=None, notes=None):
    conn.execute("""
        INSERT INTO om_scan_log (source_type, source_id, subject, result, incident_id, notes)
        VALUES (?,?,?,?,?,?)
    """, (source_type, source_id, subject, result, incident_id, notes))

# -- Gmail auth ----------------------------------------------------------------

def get_gmail_service(config):
    """Mail client for reading AlsoEnergy alert mail.

    Backlog W9.4: get_mail_provider honours the tenant.json backend switch
    (Gmail or office365) instead of the raw get_email_client(...)._svc pin.
    Token lookup mirrors the old adapter: token-om.json then credentials.json.
    """
    from core.providers.mail import get_mail_provider
    try:
        return get_mail_provider(purpose="om")
    except Exception as exc:
        print(f"WARNING: mail auth failed: {exc}")
        return None

# -- Gmail fetch helpers -------------------------------------------------------

def search_messages(service, query, max_results=100, **fetch_kwargs):
    """List messages via MailProvider.fetch_messages.

    Returns the same dict-stub shape callers expect ({id, threadId}) so the
    surrounding consumers stay unchanged — provider-neutral surface (W9.4).
    ``fetch_kwargs`` forwards the structured params (after/before/…) so a
    caller never has to reach for a Gmail-only operator (W11.4).
    """
    results = []
    page_token = None
    while True:
        page = service.fetch_messages(
            query=query,
            max_results=min(max_results - len(results), 100),
            page_token=page_token,
            # Identity only — every id here is fetched in full by get_message()
            # a few lines later at the call sites. Hydrating would add one
            # metadata round trip per message (200 of them on the alert scan)
            # to populate fields nothing reads.
            hydrate=False,
            **fetch_kwargs,
        )
        for m in page.messages:
            results.append({
                "id": m.message_id,
                # thread_id is the portable field; raw["threadId"] is Gmail-only.
                "threadId": m.thread_id or (m.raw or {}).get("threadId"),
            })
        page_token = page.next_page_token
        if not page_token or len(results) >= max_results:
            break
    return results[:max_results]

def get_message(service, msg_id):
    """Provider-neutral message (+ body) via MailProvider (W11.3).

    W9.4 returned the raw Gmail payload (get_full_message) and every consumer
    here walked ``payload.parts`` / ``payload.headers`` — a Gmail-only shape
    with no Graph equivalent. W11.3 moves onto ``get_message(include_body=True)``
    which carries subject/from/body on the neutral ``MailMessage``, so the
    surrounding consumers read the same data on both backends.
    """
    return service.get_message(msg_id, include_body=True)

def get_header(msg, name):
    """Best-effort header lookup on a MailMessage.

    The protocol exposes subject/from_/date as first-class fields; anything
    else is not available from either backend's cheap fetch, and no consumer
    in this file needs more.
    """
    name_l = name.lower()
    if name_l == "subject":
        return getattr(msg, "subject", "") or ""
    if name_l == "from":
        return getattr(msg, "from_", "") or ""
    if name_l == "date":
        return getattr(msg, "date", "") or ""
    return ""

def get_subject(msg):
    return getattr(msg, "subject", "") or ""

def _decode_part(part):
    data = part.get("body", {}).get("data", "")
    if not data:
        return "", part.get("mimeType", "")
    raw = base64.urlsafe_b64decode(data + "==")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return text, part.get("mimeType", "")

def decode_body(payload):
    """
    Extract the best text content from a message that is ALREADY a MailMessage.

    W11.3: ``get_message(include_body=True)`` returns the decoded plain text on
    ``MailMessage.body`` and the raw markup on ``MailMessage.html_body``, so
    this no longer needs to recurse Gmail's ``payload.parts``. Returns
    (plain_text, html_text) exactly as the old payload walk did.

    Both halves are load-bearing and the first W11 version returned neither
    correctly (fixed 2026-08-12):

      - ``html_text`` was hardcoded to ''. ``_parse_brief_rows`` and
        ``process_format_b`` both try an HTML *table* parse first — "more
        reliable structure" — and only fall back to text. An always-empty html
        half does not error; it silently retires the reliable path.
      - ``plain_text`` came back whitespace-collapsed from the provider, so
        ``_parse_brief_rows``' ``split("\\n")`` saw one line and its
        ``\\t``/two-space column split found no columns. Zero rows parsed, and
        the daily brief logged "skipped" on every run.
    """
    if hasattr(payload, "body"):
        return (payload.body or ""), (getattr(payload, "html_body", "") or "")
    return "", ""

# -- Email helpers (for drafting close-out emails) -----------------------------

def _build_mime_email(to, subject, body):
    """Build a MIME message for Gmail API."""
    msg = MIMEMultipart("alternative")
    msg["To"]      = to
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))
    return msg

def _encode_mime_message(msg):
    """Encode MIME message to base64url string for Gmail API."""
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()

def draft_email(gmail, to, subject, body, thread_id=None):
    """Save as a draft. Returns (draft_id, message_id, None) or (None, None, None).

    ``thread_id`` is accepted for call-site compatibility but deliberately NOT
    passed to the provider: feeding a threadId back into drafts().create
    produces a malformed draft (empty To/body) that 404s once sent — see
    3-dispatch.py:1157, which already stopped doing this (W9.4).
    """
    if not gmail:
        print("  [draft_email] WARNING: mail service not available — skipping draft")
        return None, None, None
    draft = gmail.create_draft(to=to, subject=subject, body=body)
    return draft.draft_id, draft.message_id, None

def _get_vendor_email(conn, vendor_id):
    """Look up vendor dispatch email from vendor_contacts table."""
    if not vendor_id:
        return None
    row = conn.execute(
        "SELECT dispatch_email, company_name FROM vendor_contacts WHERE vendor_id=?",
        (vendor_id,)
    ).fetchone()
    if row and row["dispatch_email"]:
        return row["dispatch_email"]
    return None

def _get_admin_email(config):
    """Get admin email from config for close-out email From field."""
    return config.get("admin_email", config.get("email", {}).get("admin_email", ""))

def _already_has_closeout_draft(conn, incident_id):
    """Check if a close-out draft already exists for this incident."""
    row = conn.execute(
        "SELECT 1 FROM dispatch_log "
        "WHERE incident_id=? AND action IN ('closeout_draft', 'redispatch_draft') "
        # A draft_failed / send_failed row means no mail exists, and a pending
        # row is resolved (adopted or flagged) by deliver_once - neither may
        # block. A sent close-out counts exactly like a drafted one.
        "AND COALESCE(status, 'draft_created') IN (?, ?) "
        "LIMIT 1",
        (incident_id, *DELIVERED_STATUSES)
    ).fetchone()
    return row is not None

# -- HTML table parser for daily brief ----------------------------------------

class TableParser(HTMLParser):
    """Extracts rows from an HTML table as lists of cell strings."""
    def __init__(self):
        super().__init__()
        self.rows = []
        self._current_row = None
        self._current_cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._current_row = []
        elif tag in ("td", "th") and self._current_row is not None:
            self._current_cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._current_cell is not None:
            self._current_row.append(" ".join(self._current_cell).strip())
            self._current_cell = None
        elif tag == "tr" and self._current_row is not None:
            if any(c.strip() for c in self._current_row):
                self.rows.append(self._current_row)
            self._current_row = None

    def handle_data(self, data):
        if self._current_cell is not None:
            self._current_cell.append(data)

def strip_html_simple(html):
    """Fast plain-text extraction from HTML."""
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    return text.strip()

def get_attachment_xlsx(service, msg_id, payload=None):
    """Find first .xlsx attachment and return (filename, bytes) or (None, None).

    W11.3: ``fetch_attachments`` returns ``[MailAttachment(filename, content,
    content_type)]`` on BOTH backends, so the parts-walk is gone entirely —
    filter for ``.xlsx`` on the filename. ``payload`` is accepted and ignored:
    it used to be the Gmail payload the walk needed; callers no longer pass it.
    """
    for att in service.fetch_attachments(msg_id):
        if att.filename.lower().endswith(".xlsx"):
            return att.filename, att.content
    return None, None

# -- Incident helpers ----------------------------------------------------------

# Cache of known AE site names loaded from inverter_registry (populated on first call)
_AE_SITE_NAME_CACHE: list = []

def _load_ae_site_cache(conn):
    """Populate _AE_SITE_NAME_CACHE from inverter_registry (once per run)."""
    global _AE_SITE_NAME_CACHE
    if not _AE_SITE_NAME_CACHE:
        rows = conn.execute(
            "SELECT DISTINCT ae_site_name FROM inverter_registry ORDER BY ae_site_name"
        ).fetchall()
        _AE_SITE_NAME_CACHE = [r["ae_site_name"] for r in rows]
    return _AE_SITE_NAME_CACHE

def resolve_ae_site_name(conn, raw_name: str) -> str:
    """
    Map a raw AE site name (from an email subject or body) to the canonical
    ae_site_name stored in inverter_registry.

    Three-tier strategy:
      1. Exact match (case-insensitive)
      2. Fuzzy match via difflib (handles minor typos / punctuation differences)
      3. LLM semantic match (handles abbreviations like "Entity5" ->
         "Entity 5 LLC")

    Returns the canonical name if a confident match is found, otherwise returns
    raw_name unchanged (so the incident is still created; 2_triage.py will just
    have a NULL site_id rather than silently skipping the alert).
    """
    import difflib

    known = _load_ae_site_cache(conn)
    if not known:
        return raw_name   # registry empty -- can't resolve, pass through

    raw_stripped = raw_name.strip()

    # Tier 1: exact (case-insensitive)
    for k in known:
        if k.lower() == raw_stripped.lower():
            return k

    # Tier 2: fuzzy
    best_ratio, best_match = 0.0, None
    for k in known:
        ratio = difflib.SequenceMatcher(None, raw_stripped.lower(), k.lower()).ratio()
        if ratio > best_ratio:
            best_ratio, best_match = ratio, k
    if best_ratio >= 0.72:
        if best_match.lower() != raw_stripped.lower():
            print(f"  [site-resolve] fuzzy: {raw_name!r} -> {best_match!r} (ratio={best_ratio:.2f})")
        return best_match

    # Tier 3: LLM
    if _LLM_IDENTITY:
        try:
            matched = _oh.resolve_site_name(raw_stripped, known)
            if matched:
                print(f"  [site-resolve] LLM: {raw_name!r} -> {matched!r}")
                return matched
        except Exception as exc:
            print(f"  [site-resolve] LLM error: {exc}")

    print(f"  [site-resolve] NO MATCH for {raw_name!r} -- creating incident with unresolved site name")
    return raw_name

def _find_registry_inverter(conn, site_name, inv_name):
    """Find inverter_id in inverter_registry: exact, then normalised name.
    Returns inverter_id or None.
    """
    reg_rows = conn.execute(
        "SELECT inverter_id, ae_inverter_name FROM inverter_registry "
        "WHERE ae_site_name = ?",
        (site_name,)
    ).fetchall()
    if not reg_rows:
        return None
    # Tier 1: exact name match
    for r in reg_rows:
        if r["ae_inverter_name"].strip().lower() == inv_name.strip().lower():
            return r["inverter_id"]

    # Tier 2: normalized name match
    api_norm = _norm_inv_name(inv_name)
    for r in reg_rows:
        if _norm_inv_name(r["ae_inverter_name"]) == api_norm:
            return r["inverter_id"]

    # No tier 3. A difflib ratio >= 0.6 matched an UNREGISTERED "Inv 12" onto the
    # registered "Inv 1" (everything agrees except the digit that IS the device),
    # so the new inverter's history overwrote its sibling's row. An inverter not
    # in the registry is a no_match, counted and printed, never a guess.
    return None

def ingest_inverter_day(conn, report_date, readings, source="api", dry_run=False):
    """Single writer for per-inverter daily CF history + registry cache.

    Root cause this fixes: two inline UPDATEs (brief path at :463 and the
    API path at :1847, the latter a verbatim copy of the matching logic
    above) overwrote inverter_registry.last_cf_* on every run, so a
    per-inverter reading destroyed the previous one and no history existed
    anywhere. This function is the only writer of the last_cf_* cache, and
    the only upsert path into inverter_cf_daily; the one other writer is
    backfill-inverter-cf.py, which fills historical gaps with
    ON CONFLICT DO NOTHING and never touches the cache.

    readings: iterable of dicts with keys:
        ae_site_name      (resolved registry site name)
        ae_inverter_name
        cf_pct            (float | None; None = unknown, never 0.0)
        energy_kwh        (float | None)
        hours_reported    (int | None)
        rated_kw          (float | None; the divisor actually used to
                           compute cf_pct, when the feed supplies one —
                           falls back to the registry nameplate, which is
                           NOT always the same number as ae_lib's
                           extracted ratedKw)
        status            (str | None; None = unknown)
        site_avg_cf_pct   (float | None)
    source: provenance stamp written to inverter_cf_daily.source
        (api | brief | backfill_bindata | backfill_incident)

    Returns {"updated": int, "no_match": int, "unknown": int}.
    Unknown rows (cf_pct is None) are persisted with NULL status so they are
    recorded but never classify into a fault, and are counted separately.
    A matched inverter is upserted on (inverter_id, report_date) — a re-run
    of the same date updates in place, it never duplicates.
    """
    updated = no_match = unknown = 0
    for row in readings:
        site = row["ae_site_name"]
        name = row["ae_inverter_name"]
        cf_pct = row.get("cf_pct")
        if cf_pct is None:
            unknown += 1
        match_id = _find_registry_inverter(conn, site, name)
        if not match_id:
            no_match += 1
            print(f"  [cf-history] no registry match: {site[:30]} | {name[:30]}")
            continue
        # Prefer the divisor the feed actually divided by; a registry
        # nameplate stored next to a cf_pct computed against a different
        # rating makes the row unreconstructable from its own columns.
        rated_kw = row.get("rated_kw")
        if rated_kw is None:
            rated_row = conn.execute(
                "SELECT rated_kw FROM inverter_registry WHERE inverter_id = ?",
                (match_id,)
            ).fetchone()
            rated_kw = rated_row["rated_kw"] if rated_row else None
        updated += 1
        if dry_run:
            continue
        conn.execute("""
            INSERT INTO inverter_cf_daily
                (inverter_id, report_date, cf_pct, energy_kwh, hours_reported,
                 rated_kw, status, site_avg_cf_pct, source,
                 ae_site_name, ae_inverter_name)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (inverter_id, report_date) DO UPDATE SET
                cf_pct           = excluded.cf_pct,
                energy_kwh       = excluded.energy_kwh,
                hours_reported   = excluded.hours_reported,
                rated_kw         = excluded.rated_kw,
                status           = excluded.status,
                site_avg_cf_pct  = excluded.site_avg_cf_pct,
                source           = excluded.source,
                ae_site_name     = excluded.ae_site_name,
                ae_inverter_name = excluded.ae_inverter_name
        """, (match_id, report_date, cf_pct, row.get("energy_kwh"),
              row.get("hours_reported"), rated_kw, row.get("status"),
              row.get("site_avg_cf_pct"), source, site, name))
        # Registry cache stays the newest reading — never regress an older date
        # over a newer one (a backfill must not reset the dashboard).
        conn.execute("""
            UPDATE inverter_registry
            SET last_cf_pct     = ?,
                last_cf_status  = ?,
                last_cf_date    = ?,
                site_avg_cf_pct = ?
            WHERE inverter_id = ?
              AND (last_cf_date IS NULL OR ?::date >= last_cf_date::date)
        """, (cf_pct, row.get("status"), report_date,
              row.get("site_avg_cf_pct"), match_id, report_date))
    return {"updated": updated, "no_match": no_match, "unknown": unknown}

def _date_str(d) -> str:
    return str(d)[:10]

def _row_get(row, key, default=None):
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v

def _registry_inverter_id(conn, existing, site, device):
    """Best inverter_id for a reading: the ticket's own FK, else the registry."""
    if existing is not None and _row_get(existing, "inverter_id"):
        return existing["inverter_id"]
    return _find_registry_inverter(conn, site, device)

def _consecutive_days(conn, inverter_id, report_date, predicate_sql, limit):
    """Length of the run of consecutive report days ending at ``report_date``
    whose stored row satisfies ``predicate_sql`` (a condition on the
    inverter_cf_daily row). The current day counts as 1 — the caller has
    already classified it — and the walk goes back one calendar day at a time,
    so a MISSING day ends the run: two normal readings a week apart are not
    "two consecutive normal days"."""
    if not inverter_id:
        return 0
    rows = conn.execute(
        "SELECT report_date FROM inverter_cf_daily "
        "WHERE inverter_id = ? AND report_date < ? AND " + predicate_sql + " "
        "ORDER BY report_date DESC LIMIT ?",
        (inverter_id, _date_str(report_date), limit)).fetchall()
    streak = 1
    expected = datetime.strptime(_date_str(report_date), "%Y-%m-%d").date() - timedelta(days=1)
    for r in rows:
        if datetime.strptime(_date_str(r["report_date"]), "%Y-%m-%d").date() != expected:
            break
        streak += 1
        expected -= timedelta(days=1)
    return streak

def _normal_streak(conn, inverter_id, report_date, need):
    return _consecutive_days(conn, inverter_id, report_date,
                             "status = 'normal'", max(need, 1))

def _unknown_streak(conn, inverter_id, report_date, need):
    return _consecutive_days(conn, inverter_id, report_date,
                             "cf_pct IS NULL", max(need, 1))

# Close-out drafts queued by the CF lifecycle while it runs inside a
# ``per_item`` SAVEPOINT. ``create_draft_once`` COMMITS (intent first, then the
# result), and a commit ends the transaction the savepoint lives in — so drafting
# inside the block made ``RELEASE SAVEPOINT`` fail and aborted the rest of the
# day's CF pass at the first ticket that returned to normal. The lifecycle queues
# the draft; the caller commits the item's rows and then drains the queue
# (commit, then acknowledge).
_DEFERRED_CLOSEOUTS: list = []
_DEFER_CLOSEOUTS = False


def _draft_closeout(conn, gmail_service, existing, site, device, cf_pct,
                    site_avg_pct, report_date, note):
    if _DEFER_CLOSEOUTS:
        _DEFERRED_CLOSEOUTS.append((gmail_service, existing, site, device,
                                    cf_pct, site_avg_pct, report_date, note))
        return
    _draft_closeout_now(conn, gmail_service, existing, site, device, cf_pct,
                        site_avg_pct, report_date, note)


def run_cf_lifecycle_item(conn, name, reading, report_date, gmail_service=None):
    """One reading's lifecycle in its own SAVEPOINT, then its close-out drafts.

    Returns the lifecycle counts, or None when the item failed (recorded on
    HEALTH by ``per_item``). Both feeds (brief + CF API) call this."""
    global _DEFER_CLOSEOUTS
    lc = None
    del _DEFERRED_CLOSEOUTS[:]
    _DEFER_CLOSEOUTS = True
    try:
        with per_item(conn, name, health=HEALTH):
            lc = apply_cf_incident_lifecycle(conn, reading, report_date,
                                             gmail_service=gmail_service)
    finally:
        _DEFER_CLOSEOUTS = False
    queued = list(_DEFERRED_CLOSEOUTS)
    del _DEFERRED_CLOSEOUTS[:]
    if lc is None or not queued:
        return lc
    conn.commit()            # the status move is durable before the draft exists
    for args in queued:
        _draft_closeout_now(conn, *args)
    return lc


def _draft_closeout_now(conn, gmail_service, existing, site, device, cf_pct,
                        site_avg_pct, report_date, note):
    """Draft the vendor close-out email once. A provider failure is a recorded
    side-effect failure (exit 2), never an exception that discards the day's
    ingest — a Gmail 5xx on ONE draft used to lose every alert and CF row."""
    if _already_has_closeout_draft(conn, existing["incident_id"]):
        print(f"  [CF] NORMAL   {site[:35]} | {device[:28]} -> close-out draft already exists")
        return
    vendor_email = _get_vendor_email(conn, _row_get(existing, "vendor_id"))
    if not (vendor_email and gmail_service):
        print(f"  [CF] NORMAL   {site[:35]} | {device[:28]} -> PENDING_CLOSEOUT "
              "(no vendor email, skipping draft)")
        return
    subject = f"Close-Out: {device} at {site} — Now Operating Normally"
    avg = f", site avg={site_avg_pct:.1f}%" if site_avg_pct else ""
    body = (
        f"Hello,\n\n"
        f"This is an automated notification that inverter {device} "
        f"at site {site} is now operating normally "
        f"(CF={cf_pct:.1f}%{avg} as of {report_date}).\n\n"
        f"The original issue ({_row_get(existing, 'fault_type', 'unknown')}) "
        f"appears to have been resolved. "
        f"Please confirm if this ticket can be closed.\n\n"
        f"Incident ID: {existing['incident_id']}\n\n"
        f"Thank you,"
    )
    how = "send" if outbound_settings().sends("om_vendor") else "draft"
    try:
        made = deliver_once(conn, gmail_service, existing["incident_id"],
                            "closeout_draft", to=vendor_email, subject=subject,
                            body=body, mode="auto", notes=note, how=how)
        verb = "SENT " if made.sent else "DRAFT"
        print(f"  [CF] {verb}    {site[:35]} | {device[:28]} -> close-out email "
              f"{'sent' if made.sent else 'drafted'} to {vendor_email}")
    except Exception as exc:
        HEALTH.side_effect_failed(
            f"close-out draft for incident {existing['incident_id']}: "
            f"{type(exc).__name__}: {exc}")
        print(f"  [CF] (!) close-out draft failed for incident "
              f"{existing['incident_id']}: {exc}")

def apply_cf_incident_lifecycle(conn, reading, report_date, gmail_service=None):
    """Run the CF-driven incident lifecycle for one reading on the given date.

    Historically this lifecycle (non-working -> HIGH_PRIORITY ticket,
    underperforming -> BATCH, normal -> auto-close / PENDING_CLOSEOUT + vendor
    close-out draft) lived ONLY in the daily-brief path, so the CF-API path
    never created tickets. Under an API-first feed order the brief no longer
    runs on success, so without sharing this lifecycle the platform would
    silently stop raising dispatch tickets for dead/underperforming inverters.
    Both feeds now call this; neither may duplicate it.

    Callers must not invoke this in dry-run mode (it writes; dry-run proves
    nothing about SQL).

    Status moves go through ``core.incident_state.transition`` (D8).

    A "Normal" reading does NOT close a ticket by itself. Only a CF-derived
    ticket (no ``ae_alert_id``) that nobody was dispatched to closes, and only
    after ``thresholds.normal_days_to_close`` (default 2) consecutive normal
    days in ``inverter_cf_daily``. An alert-raised ticket (AFCI arc-fault 418 is
    fire-safety-critical and can read Normal CF while the fault is live) stays
    open: its alert clearing is what ends it.

    reading keys: ae_site_name, ae_inverter_name, cf_pct, status,
                  site_avg_cf_pct
    Returns {"new"|"updated"|"closeout"|"normal": int}.
    """
    site = reading["ae_site_name"]
    device = reading["ae_inverter_name"]
    cf_pct = reading.get("cf_pct")
    effective_status = reading.get("status") or ""
    site_avg_pct = reading.get("site_avg_cf_pct")
    out = {"new": 0, "updated": 0, "closeout": 0, "normal": 0}

    if effective_status == "unknown" or cf_pct is None:
        print(f"  [CF] UNKNOWN  {site[:35]} | {device[:28]} (no CF value — not a fault)")
        # One unknown day is a comms glitch. confirmation_days of them in a row
        # is a dark inverter, and "no data" is not "fine": open a ticket.
        need = _threshold("confirmation_days", 3)
        existing = find_open_incident(conn, site, device)
        inv_id = _registry_inverter_id(conn, existing, site, device)
        if existing is None and inv_id and \
                _unknown_streak(conn, inv_id, report_date, need) >= need:
            inc_id = create_incident(
                conn, site, device, "inverter", "No Data",
                f"No CF reading for {need}+ consecutive days (last {report_date})",
                _date_str(report_date) + "T00:00:00", priority=None)
            log_scan(conn, "cf_feed", f"cf:{report_date}:{inc_id}",
                     f"CF {report_date} {site} {device}", "new_incident",
                     incident_id=inc_id,
                     notes=f"No Data for {need} consecutive days")
            out["new"] += 1
            print(f"  [CF] NEW      {site[:35]} | {device[:28]} | NO DATA {need}d")
        return out

    existing = find_open_incident(conn, site, device)

    if effective_status == "non-working":
        priority = "HIGH_PRIORITY"
        if existing:
            enrich_incident(conn, existing["incident_id"], priority=priority,
                            local_site_avg_pct=site_avg_pct, signal="cf_fault")
            out["updated"] += 1
            print(f"  [CF] FAULT    {site[:35]} | {device[:28]} | HIGH_PRIORITY")
        else:
            inc_id = create_incident(
                conn, site, device, "inverter",
                "Non-Working", "CF~0",
                _date_str(report_date) + "T00:00:00", priority=priority,
                local_site_avg_pct=site_avg_pct,
            )
            log_scan(conn, "cf_feed", f"cf:{report_date}:{inc_id}",
                     f"CF {report_date} {site} {device}",
                     "new_incident", incident_id=inc_id,
                     notes=f"Non-Working on {report_date}")
            out["new"] += 1
            print(f"  [CF] NEW      {site[:35]} | {device[:28]} | HIGH_PRIORITY")

    elif effective_status == "underperforming":
        priority = "BATCH"
        # Priority only escalates while a ticket is open. A unit an alert (or an
        # earlier CF day) already made HIGH_PRIORITY that now reads merely
        # underperforming has not been fixed; dropping it to BATCH would send it
        # back to the 14-day timeout queue.
        if existing and existing["priority"] == "HIGH_PRIORITY":
            priority = "HIGH_PRIORITY"
        if existing:
            enrich_incident(conn, existing["incident_id"], priority=priority,
                            local_site_avg_pct=site_avg_pct, signal="cf_fault")
            out["updated"] += 1
            print(f"  [CF] FAULT    {site[:35]} | {device[:28]} | {priority}")
        else:
            inc_id = create_incident(
                conn, site, device, "inverter",
                "Underperforming", f"CF={cf_pct:.1f}%",
                _date_str(report_date) + "T00:00:00", priority=priority,
                local_site_avg_pct=site_avg_pct,
            )
            log_scan(conn, "cf_feed", f"cf:{report_date}:{inc_id}",
                     f"CF {report_date} {site} {device}",
                     "new_incident", incident_id=inc_id,
                     notes=f"Underperforming on {report_date}, CF={cf_pct:.1f}%")
            out["new"] += 1
            print(f"  [CF] NEW      {site[:35]} | {device[:28]} | BATCH")

    else:  # Normal
        out["normal"] += 1
        if existing:
            has_live_alert = bool(_row_get(existing, "ae_alert_id"))
            at = _date_str(report_date) + "T00:00:00"
            if existing["status"] in ("MONITORING", "BATCH_QUEUE"):
                # Nobody was dispatched. A CF-derived ticket closes after N
                # consecutive normal days; an alert ticket is left to its alert.
                if has_live_alert:
                    print(f"  [CF] NORMAL   {site[:35]} | {device[:28]} -> alert "
                          f"ticket #{existing['incident_id']} stays open "
                          "(CF normal does not clear an AE alert)")
                else:
                    need = _threshold("normal_days_to_close", 2)
                    inv_id = _registry_inverter_id(conn, existing, site, device)
                    streak = _normal_streak(conn, inv_id, report_date, need)
                    if streak >= need:
                        transition(conn, existing, "auto_close", at=at,
                                   note=f"Auto-closed: CF normal {streak} consecutive days")
                        out["closeout"] += 1
                        print(f"  [CF] CLOSED   {site[:35]} | {device[:28]} -> "
                              f"auto-closed (Normal {streak}d)")
                    else:
                        print(f"  [CF] NORMAL   {site[:35]} | {device[:28]} -> "
                              f"normal day {streak}/{need}, ticket stays open")
            elif existing["status"] in ("DISPATCHED", "VENDOR_CONFIRMED", "PARTS_PENDING"):
                # Vendor is involved — transition to PENDING_CLOSEOUT + draft close-out email
                transition(conn, existing, "cf_normal", at=at)
                _draft_closeout(conn, gmail_service, existing, site, device,
                                cf_pct, site_avg_pct, report_date,
                                "Auto-drafted when CF showed normal")
            elif existing["status"] == "PENDING_CLOSEOUT":
                # Already in closeout — just update ae_normal_at if not set
                transition(conn, existing, "cf_normal", at=at)
                _draft_closeout(conn, gmail_service, existing, site, device,
                                cf_pct, site_avg_pct, report_date,
                                "Auto-drafted when CF showed normal (PENDING_CLOSEOUT)")
                print(f"  [CF] NORMAL   {site[:35]} | {device[:28]} -> still PENDING_CLOSEOUT")
    return out

def _api_rows_exist(conn, target_date) -> bool:
    """API-sourced history for the date? The old gate skipped on ANY
    cf_daily_summary site-level row, so a brief-written (or historical) row
    suppressed the per-inverter API refresh and let the brief's values stand.
    Presence is now measured on the history table's provenance only."""
    row = conn.execute(
        "SELECT 1 FROM inverter_cf_daily "
        "WHERE report_date = ? AND source IN ('api', 'backfill_bindata') LIMIT 1",
        (target_date,)
    ).fetchone()
    return row is not None

def _should_fetch_api(api_rows_exist: bool, force: bool) -> str:
    """Feed-precedence decision for a date: 'skip' or 'api'.

    When API-sourced history already exists and --force is absent the date is
    skipped entirely — the brief is NOT consulted, which is the owner's
    requirement (the brief runs only when the API call fails). This pure
    function is what the precedence unit tests pin.
    """
    if api_rows_exist and not force:
        return "skip"
    return "api"

def _pick_brief_for_date(service, config, target_date, date_q):
    """Find the daily-brief message whose subject date matches target.

    W11 review fix: the date used to be a bare ``YYYY/MM/DD`` token appended to
    the query. That is not an operator on either backend — Gmail full-text
    searches it and Graph would ship it to ``$search`` — so it narrowed nothing
    reliably and was not portable. The window is now a structured after/before
    pair, and the exact day is still verified against the SUBJECT below, which
    is what actually decides the match.
    """
    del date_q  # superseded by the structured window
    brief_cfg    = config["email"]["streams"]["daily_brief"]
    brief_sender = brief_cfg.get("sender", "")
    _sender_cl   = f" from:{brief_sender}" if brief_sender else ""
    brief_q      = f'subject:"{brief_cfg["subject_prefix"]}"{_sender_cl}'
    # The brief for day D is delivered on D or shortly after; keep the window
    # generous and let the subject-date check do the precision work.
    _want_day = datetime.strptime(target_date, "%Y-%m-%d")
    brief_msgs = search_messages(
        service, brief_q, max_results=10,
        after=(_want_day - timedelta(days=1)).strftime("%Y/%m/%d"),
        before=(_want_day + timedelta(days=3)).strftime("%Y/%m/%d"),
    )
    want = datetime.strptime(target_date, "%Y-%m-%d").strftime("%m-%d-%Y")
    for ref in brief_msgs:
        msg = get_message(service, ref["id"])
        subj = get_subject(msg)
        m = RE_BRIEF_SUBJECT.search(subj)
        if m:
            try:
                subj_date = datetime.strptime(m.group(1), "%m-%d-%Y").strftime("%m-%d-%Y")
            except ValueError:
                continue
            if subj_date == want:
                return msg
    return None

def _process_brief_for_date(conn, service, config, target_date, dry_run) -> bool:
    """Fallback: parse the daily brief email for a date whose API fetch failed."""
    if not service:
        print("  [brief-fallback] no Gmail service — cannot parse brief")
        return False
    date_q = datetime.strptime(target_date, "%Y-%m-%d").strftime("%Y/%m/%d")
    msg = _pick_brief_for_date(service, config, target_date, date_q)
    if not msg:
        print(f"  [brief-fallback] no daily brief email for {target_date} — "
              "date stays unknown/empty (never fabricated)")
        return False
    msg_id = msg.message_id
    if already_processed(conn, msg_id):
        print("  [brief-fallback] brief already processed — skipping")
        return True
    subj = get_subject(msg)
    plain, html = decode_body(msg)
    process_daily_brief(conn, msg_id, subj, plain, html, dry_run,
                        config=config, gmail_service=service)
    return True

def _run_cf_for_date(conn, config, service, target_date, dry_run, force=False):
    """API primary; brief fallback. Returns a small summary dict."""
    if _should_fetch_api(_api_rows_exist(conn, target_date), force) == "skip":
        gap = _sites_without_api_rows(conn, target_date)
        if not gap:
            print(f"  -> {target_date} already has API CF history — skipping")
            return {"status": "skipped", "date": target_date}
        print(f"  -> {target_date} has API history but no row for {len(gap)} "
              f"site(s) ({', '.join(gap[:5])}) — refetching")

    result = process_cf_api(conn, config, target_date, dry_run, gmail_service=service)
    if result.get("ok"):
        if result.get("missing_sites"):
            HEALTH.degraded(f"CF {target_date}: no data for "
                            f"{len(result['missing_sites'])} site(s): "
                            f"{', '.join(result['missing_sites'][:6])}")
        return {"status": "api_ok", "date": target_date, "result": result}

    if not dry_run:
        log_scan(conn, "cf_csv", f"api:{target_date}", f"CF API {target_date}",
                 "error",
                 notes=f"API fetch failed: {result.get('error')}; brief fallback used")
    print(f"  [CF API] (!) failed for {target_date} — brief fallback: "
          f"{result.get('error')}")
    brief_ok = _process_brief_for_date(conn, service, config, target_date, dry_run)
    if not brief_ok:
        HEALTH.degraded(f"CF {target_date}: neither the API nor a daily brief "
                        f"produced data ({result.get('error')})")
    return {"status": "brief_fallback", "date": target_date,
            "brief_processed": brief_ok, "error": result.get("error")}

# Fallback thresholds when cf_report_lib is not available
_CF_NONPERFORMING = 0.01
_CF_UNDERPERFORM_RATIO = 0.75

def _reclassify_status(status: str, cf_pct: float, site_avg_pct: float | None) -> str:
    """Re-classify inverter status using our own thresholds.
    The daily brief email may label inverters as 'normal' when our thresholds
    say they are underperforming (< 75% of site avg) or non-working (< 0.01%).
    Only upgrades status — never downgrades.
    """
    nonperf = CF_NONPERFORMING if _AE_LIB_OK else _CF_NONPERFORMING
    ratio_thresh = CF_UNDERPERFORM_RATIO if _AE_LIB_OK else _CF_UNDERPERFORM_RATIO

    # Unreadable reading: UNKNOWN, never 0.0 and never a fault.
    if cf_pct is None:
        return "unknown"

    # Non-working: CF essentially zero
    if cf_pct < nonperf:
        return "non-working"
    # Underperforming: CF < 75% of site average (only if we have a site avg)
    if site_avg_pct and site_avg_pct > 0 and cf_pct < site_avg_pct * ratio_thresh:
        return "underperforming"
    # Otherwise keep the original status (never downgrade)
    return status

def find_open_incident(conn, ae_site_name, ae_inverter_name):
    """Return the most recent non-CLOSED incident for this site+inverter, or None.

    4-tier lookup to handle AE inverter name variants across email formats:
      1. Exact match (fast path — current behavior)
      2. inverter_id FK match (same registry entry, different name string)
      3. Normalized name match (strips kW suffix, serial parens, whitespace)
      4. Gemini LLM semantic match with open-incidents RAG context
    """
    # Tier 1: exact match
    row = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE ae_site_name=? AND ae_inverter_name=?
          AND status NOT IN ('CLOSED')
        ORDER BY created_at DESC LIMIT 1
    """, (ae_site_name, ae_inverter_name)).fetchone()
    if row:
        return row

    # Tier 2: inverter_id FK match (same registry entry, different name string)
    inv_row = conn.execute(
        "SELECT inverter_id, site_id FROM inverter_registry "
        "WHERE ae_site_name=? AND ae_inverter_name=?",
        (ae_site_name, ae_inverter_name)
    ).fetchone()
    if inv_row and inv_row["inverter_id"]:
        row = conn.execute("""
            SELECT * FROM incident_tracker
            WHERE inverter_id=? AND status NOT IN ('CLOSED')
            ORDER BY created_at DESC LIMIT 1
        """, (inv_row["inverter_id"],)).fetchone()
        if row:
            print(f"  [dedup:T2] inverter_id match: {ae_inverter_name!r} -> "
                  f"incident #{row['incident_id']} (stored: {row['ae_inverter_name']!r})")
            return row

    # Tier 3: normalized name match across all open incidents at this site
    candidates = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE ae_site_name=? AND status NOT IN ('CLOSED')
        ORDER BY created_at DESC
    """, (ae_site_name,)).fetchall()

    norm = _norm_inv_name(ae_inverter_name)
    for cand in candidates:
        if _norm_inv_name(cand["ae_inverter_name"]) == norm:
            print(f"  [dedup:T3] normalized match: {ae_inverter_name!r} -> "
                  f"incident #{cand['incident_id']} (stored: {cand['ae_inverter_name']!r})")
            return cand

    # Tier 4: LLM semantic match with open-incidents RAG context
    if _LLM_IDENTITY and candidates:
        rag_context = [
            {"incident_id": c["incident_id"],
             "ae_inverter_name": c["ae_inverter_name"],
             "fault_type": c["fault_type"],
             "status": c["status"]}
            for c in candidates
        ]
        matched_id = _oh.resolve_inverter_match(ae_inverter_name, ae_site_name, rag_context)
        if matched_id is not None:
            for cand in candidates:
                if cand["incident_id"] == matched_id:
                    print(f"  [dedup:T4] LLM match: {ae_inverter_name!r} -> "
                          f"incident #{matched_id} "
                          f"(stored: {cand['ae_inverter_name']!r})")
                    return cand

    return None

def create_incident(conn, ae_site_name, ae_inverter_name, device_type,
                    fault_type, fault_details, detected_at, priority,
                    duration=None, ae_alert_id=None,
                    ae_site_numeric_id=None, ae_hardware_numeric_id=None,
                    ae_device_type=None, local_site_avg_pct=None):
    inv_row = conn.execute(
        "SELECT inverter_id, site_id FROM inverter_registry "
        "WHERE ae_site_name=? AND ae_inverter_name=?",
        (ae_site_name, ae_inverter_name)
    ).fetchone()
    site_id     = inv_row["site_id"]     if inv_row else None
    inverter_id = inv_row["inverter_id"] if inv_row else None

    # Fallback: resolve site_id from the site name alone (meters, Rule Tool
    # alerts, cluster controllers etc. are not in inverter_registry but their
    # AE site name is — without this the incident is unattributed and invisible
    # to portfolio filtering).
    if site_id is None:
        site_row = conn.execute(
            "SELECT MIN(site_id) AS site_id FROM inverter_registry "
            "WHERE ae_site_name=?",
            (ae_site_name,)
        ).fetchone()
        site_id = site_row["site_id"] if site_row else None

    # If local_site_avg_pct column doesn't exist yet, omit it from INSERT
    if _check_site_avg_col(conn):
        cur = conn.execute("""
            INSERT INTO incident_tracker (
                ae_site_name, ae_inverter_name, site_id, inverter_id,
                ae_alert_id, ae_site_numeric_id, ae_hardware_numeric_id, ae_device_type,
                device_type, fault_type, fault_details,
                detected_at, duration_at_detection, status, priority,
                local_site_avg_pct
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'MONITORING',?,?)
            RETURNING incident_id
        """, (ae_site_name, ae_inverter_name, site_id, inverter_id,
              ae_alert_id, ae_site_numeric_id, ae_hardware_numeric_id, ae_device_type,
              device_type, fault_type, fault_details,
              detected_at, duration, priority, local_site_avg_pct))
    else:
        cur = conn.execute("""
            INSERT INTO incident_tracker (
                ae_site_name, ae_inverter_name, site_id, inverter_id,
                ae_alert_id, ae_site_numeric_id, ae_hardware_numeric_id, ae_device_type,
                device_type, fault_type, fault_details,
                detected_at, duration_at_detection, status, priority
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'MONITORING',?,?)
            RETURNING incident_id
        """, (ae_site_name, ae_inverter_name, site_id, inverter_id,
              ae_alert_id, ae_site_numeric_id, ae_hardware_numeric_id, ae_device_type,
              device_type, fault_type, fault_details,
              detected_at, duration, priority))
    return cur.fetchone()["incident_id"]

def enrich_incident(conn, incident_id, signal=None, **kwargs):
    """SET any non-None kwargs on the incident row.

    ``signal`` ("alert_seen" | "cf_fault") reports that the fault is live right
    now and is applied through ``core.incident_state.transition`` (D8): it clears
    ``ae_normal_at`` - which used to be write-once, so a ticket whose alert came
    back kept its stale "normal" stamp - and re-opens a PENDING_CLOSEOUT ticket
    whose fault recurred.
    """
    if signal:
        transition(conn, {"incident_id": incident_id}, signal)
    valid = {k: v for k, v in kwargs.items() if v is not None}
    if not valid:
        return
    # If local_site_avg_pct column doesn't exist yet, silently skip it
    if "local_site_avg_pct" in valid and not _check_site_avg_col(conn):
        del valid["local_site_avg_pct"]
    if not valid:
        return
    # Priority only escalates while a ticket is open, on EVERY enrich path.
    # The alerts API re-enriches each open ticket with the alert's own
    # priority, which is BATCH for many fault codes: it silently downgraded
    # Fairhaven Civic Annex 12-14 from HIGH_PRIORITY every morning, and only the
    # CF step running afterwards raised them again — measured 2026-10-01 on a
    # run whose CF step skipped an already-processed date.
    set_parts, params = [], []
    for k, v in valid.items():
        if k == "priority":
            set_parts.append("priority = CASE WHEN priority = 'HIGH_PRIORITY' "
                             "THEN priority ELSE ? END")
        else:
            set_parts.append(f"{k}=?")
        params.append(v)
    set_clause = ", ".join(set_parts)
    # An escalation to HIGH_PRIORITY must re-enter dispatch. BATCH_QUEUE is the
    # human-review parking lot for timed-out *economic* (BATCH) calls, and
    # dispatch Action 1 selects only status='MONITORING'. Raising the priority
    # alone left a ticket HIGH_PRIORITY-in-BATCH_QUEUE, reachable by nothing
    # but a manual --dispatch-ids: Fairhaven Civic Annex inverters 12-14 went
    # non-working in June and were never dispatched.
    if valid.get("priority") == "HIGH_PRIORITY":
        set_clause += (", status = CASE WHEN status = 'BATCH_QUEUE' "
                       "THEN 'MONITORING' ELSE status END")
    conn.execute(
        f"UPDATE incident_tracker SET {set_clause}, updated_at=CURRENT_TIMESTAMP "
        f"WHERE incident_id=?",
        params + [incident_id]
    )

# -- Stream A: AlsoEnergy Format A -- Individual real-time alerts ---------------
# Subject: "Detected: Faults detected at [Site]: [Device] [AlertID]"

RE_FMT_A_SUBJECT = re.compile(
    r"Detected:\s+Faults detected at\s+(.+?):\s+(.+?)\s+\[(\d+)\]\s*$",
    re.IGNORECASE
)

def _extract(pattern, text, default=None):
    m = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
    return m.group(1).strip() if m else default

def _parse_datetime(s):
    """Parse a detected datetime string to ISO format."""
    if not s:
        return datetime.now().isoformat()
    s = s.strip()
    for fmt in ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(s, fmt).isoformat()
        except ValueError:
            continue
    return datetime.now().isoformat()

def parse_format_a(subject, plain_body):
    m = RE_FMT_A_SUBJECT.match(subject.strip())
    if not m:
        return None
    return {
        "ae_site_name":         m.group(1).strip(),
        "ae_inverter_name":     m.group(2).strip(),
        "ae_alert_id":          m.group(3).strip(),
        "ae_site_numeric_id":   _extract(r"Site\s*\[(\d+)\]",     plain_body),
        "ae_hardware_numeric_id": _extract(r"Hardware\s*\[(\d+)\]", plain_body),
        "ae_device_type":       _extract(r"Type[:\s]+([^\n\r]+)",  plain_body),
        "fault_details":        _extract(r"Details[:\s]+([^\n\r]+)", plain_body, "Off"),
        "detected_at":          _parse_datetime(
                                    _extract(r"Detected[:\s]+([^\n\r]+)", plain_body)),
        "duration":             _extract(r"Duration[:\s]+([^\n\r]+)", plain_body),
    }

def process_format_a(conn, msg_id, subject, plain_body, dry_run):
    parsed = parse_format_a(subject, plain_body)
    if not parsed:
        log_scan(conn, "ae_alert", msg_id, subject, "skipped",
                 notes="Format A subject not matched")
        return

    site   = resolve_ae_site_name(conn, parsed["ae_site_name"])
    device = parsed["ae_inverter_name"]
    alert  = parsed["ae_alert_id"]

    existing = find_open_incident(conn, site, device)
    if existing:
        if not dry_run:
            enrich_incident(conn, existing["incident_id"], signal="alert_seen",
                ae_alert_id=alert,
                ae_site_numeric_id=parsed["ae_site_numeric_id"],
                ae_hardware_numeric_id=parsed["ae_hardware_numeric_id"],
                ae_device_type=parsed["ae_device_type"],
                duration_at_detection=parsed["duration"])
            log_scan(conn, "ae_alert", msg_id, subject, "updated_incident",
                     incident_id=existing["incident_id"],
                     notes=f"Format A: enriched with alert_id={alert}")
        print(f"  [A] ENRICH  {site[:35]} | {device[:28]} | alert={alert}")
    else:
        if not dry_run:
            inc_id = create_incident(
                conn, site, device, "inverter",
                parsed.get("ae_device_type") or "Unknown fault",
                parsed["fault_details"], parsed["detected_at"],
                priority=None,  # 2_triage.py sets priority
                duration=parsed["duration"],
                ae_alert_id=alert,
                ae_site_numeric_id=parsed["ae_site_numeric_id"],
                ae_hardware_numeric_id=parsed["ae_hardware_numeric_id"],
                ae_device_type=parsed["ae_device_type"],
            )
            log_scan(conn, "ae_alert", msg_id, subject, "new_incident",
                     incident_id=inc_id,
                     notes=f"Format A: new incident, alert_id={alert}")
        print(f"  [A] NEW     {site[:35]} | {device[:28]} | alert={alert}")

# -- Stream A: AlsoEnergy Resolved notifications -------------------------------
# Subject patterns:
#   "Resolved: Resolved: Faults have been cleared at [Site]"
#   "Resolved: Resolved: Faults have been cleared at [Site]: [Device]"
#   "Resolved: Resolved: Meter error has been cleared at [Site]"
#   "Resolved: Resolved: All Rule Tool tests passed at [Site]"
# Note: double "Resolved:" prefix is what AE sends; we handle both single and double.

RE_RESOLVED_SUBJECT = re.compile(
    r"^Resolved:\s+(?:Resolved:\s+)?(.+?)\s+at\s+(.+?)(?::\s*(.+))?$",
    re.IGNORECASE
)

# Strip trailing [AlertID] that AE appends to device names in Resolved subjects
# e.g. "METER - PRODUCTION [1600874]" -> "METER - PRODUCTION"
_RE_ALERT_ID_SUFFIX = re.compile(r"\s*\[\d+\]\s*$")

def _strip_alert_id(s):
    return _RE_ALERT_ID_SUFFIX.sub("", s).strip() if s else s

# Strip status phrases AE appends to site names in Reminder subjects
# e.g. "Entity5 Grange is not responding" -> "Entity5 Grange"
_RE_SITE_STATUS_SUFFIX = re.compile(
    r"\s+(?:is not responding|is offline|has a fault|not responding|offline|is down)\s*$",
    re.IGNORECASE
)

def _clean_site_name(s):
    return _RE_SITE_STATUS_SUFFIX.sub("", s).strip() if s else s

def _norm(s):
    """Normalise a site name for comparison: Unicode dashes -> hyphen, collapse whitespace."""
    if not s:
        return s
    s = s.replace('–', '-').replace('—', '-')  # en-dash, em-dash
    return ' '.join(s.split())

def _site_in_registry(conn, site_name):
    """Return True if site_name (normalised) matches any ae_site_name in inverter_registry."""
    norm_input = _norm(site_name).lower()
    rows = conn.execute("SELECT DISTINCT ae_site_name FROM inverter_registry").fetchall()
    for r in rows:
        if _norm(r["ae_site_name"]).lower() == norm_input:
            return True
    return False

def process_resolved(conn, msg_id, subject, dry_run):
    m = RE_RESOLVED_SUBJECT.match(subject.strip())
    if not m:
        log_scan(conn, "ae_alert", msg_id, subject, "skipped",
                 notes="Resolved: subject not parseable")
        print(f"  [R] (!) could not parse: {subject[:65]}")
        return

    description = m.group(1).strip()
    site_raw    = _strip_alert_id(m.group(2).strip())
    device      = _strip_alert_id(m.group(3).strip()) if m.group(3) else None

    # Three-tier site name resolution against names actually in incident_tracker.
    # Resolved emails often use a slightly different site name than the original Detected email.
    # Normalise names (Unicode dashes -> hyphen) before comparison.
    open_sites = [r["ae_site_name"] for r in conn.execute(
        "SELECT DISTINCT ae_site_name FROM incident_tracker WHERE status NOT IN ('CLOSED')"
    ).fetchall()]
    site = site_raw
    site_raw_norm = _norm(site_raw)
    if open_sites:
        # Check normalised equality first
        norm_map = {_norm(s).lower(): s for s in open_sites}
        if site_raw_norm.lower() in norm_map:
            site = norm_map[site_raw_norm.lower()]
        elif site_raw not in open_sites:
            import difflib
            best_ratio, best_match = 0.0, None
            for s in open_sites:
                ratio = difflib.SequenceMatcher(None, site_raw_norm.lower(), _norm(s).lower()).ratio()
                if ratio > best_ratio:
                    best_ratio, best_match = ratio, s
            if best_ratio >= 0.72:
                site = best_match
            elif _LLM_IDENTITY:
                try:
                    matched = _oh.resolve_site_name(site_raw, open_sites)
                    if matched:
                        site = matched
                except Exception:
                    pass

    # Find matching open incident(s) -- try exact site+device match first, then site-only.
    # Also try a normalised LIKE fallback in case stored name has minor character differences.
    def _query_incidents(site_val, device_val):
        """Return open incident rows for site_val (and optionally device_val)."""
        rs = []
        if device_val:
            rs = conn.execute("""
                SELECT * FROM incident_tracker
                WHERE ae_site_name=? AND ae_inverter_name=?
                  AND status NOT IN ('CLOSED')
                ORDER BY created_at DESC
            """, (site_val, device_val)).fetchall()
        if not rs:
            rs = conn.execute("""
                SELECT * FROM incident_tracker
                WHERE ae_site_name=? AND status NOT IN ('CLOSED')
                ORDER BY created_at DESC
            """, (site_val,)).fetchall()
        return rs

    rows = _query_incidents(site, device)

    # Normalised LIKE fallback: strip dashes and spaces for partial match
    if not rows:
        like_pat = '%' + site_raw_norm.replace('-', '%').replace('  ', '%') + '%'
        cands = conn.execute("""
            SELECT DISTINCT ae_site_name FROM incident_tracker
            WHERE ae_site_name LIKE ? AND status NOT IN ('CLOSED')
        """, (like_pat,)).fetchall()
        if cands:
            site = cands[0]["ae_site_name"]
            rows = _query_incidents(site, device)

    if not rows:
        known = _site_in_registry(conn, site_raw)
        if known:
            label = "no open incident (benign)"
        else:
            label = "site not in registry"
        note = f"raw={site_raw!r}" if site != site_raw else ""
        print(f"  [R] NO MATCH {site_raw[:38]} | {device or '(all)'} [{label}]" +
              (f" [resolved={site!r}]" if site != site_raw else ""))
        log_scan(conn, "ae_alert", msg_id, subject, "skipped",
                 notes=f"Resolved: {label}; site={site} device={device} {note}")
        return

    updated = 0
    for inc in rows:
        inc_id = inc["incident_id"]
        if not dry_run:
            transition(conn, inc, "alert_cleared")
            updated += 1
        dev_label = inc["ae_inverter_name"] or "(unknown device)"
        print(f"  [R] RESOLVED {site[:35]} | {dev_label[:28]} | {description[:30]}")

    if not dry_run:
        log_scan(conn, "ae_alert", msg_id, subject, "updated_incident",
                 notes=f"Resolved: ae_normal_at set on {updated} incident(s); site={site}")

# -- Stream A: AlsoEnergy Reminder notifications -------------------------------
# Subject patterns:
#   "Reminder: Faults detected at [Site]: [Device]"
#   "Reminder: Inverter - [name] at [Site]"
# Action: update existing incident's updated_at; never create new incident.

RE_REMINDER_FAULTS = re.compile(
    r"^Reminder:\s+Faults detected at\s+(.+?):\s+(.+)$",
    re.IGNORECASE
)
RE_REMINDER_INVERTER = re.compile(
    r"^Reminder:\s+(.+?)\s+at\s+(.+)$",
    re.IGNORECASE
)

def process_reminder(conn, msg_id, subject, dry_run):
    site   = None
    device = None

    m = RE_REMINDER_FAULTS.match(subject.strip())
    if m:
        site   = _clean_site_name(m.group(1).strip())
        device = m.group(2).strip()
    else:
        m2 = RE_REMINDER_INVERTER.match(subject.strip())
        if m2:
            device = m2.group(1).strip()   # "Inverter - 1.6 POI # 1 (SO00001)"
            site   = _clean_site_name(m2.group(2).strip())

    if not site:
        log_scan(conn, "ae_alert", msg_id, subject, "skipped",
                 notes="Reminder: subject not parseable")
        print(f"  [M] (!) could not parse: {subject[:65]}")
        return

    # Three-tier site resolution against names in incident_tracker (normalised)
    open_sites = [r["ae_site_name"] for r in conn.execute(
        "SELECT DISTINCT ae_site_name FROM incident_tracker WHERE status NOT IN ('CLOSED')"
    ).fetchall()]
    site_norm = _norm(site)
    if open_sites:
        norm_map = {_norm(s).lower(): s for s in open_sites}
        if site_norm.lower() in norm_map:
            site = norm_map[site_norm.lower()]
        elif site not in open_sites:
            import difflib
            best_ratio, best_match = 0.0, None
            for s in open_sites:
                ratio = difflib.SequenceMatcher(None, site_norm.lower(), _norm(s).lower()).ratio()
                if ratio > best_ratio:
                    best_ratio, best_match = ratio, s
            if best_ratio >= 0.72:
                site = best_match
            elif _LLM_IDENTITY:
                try:
                    matched = _oh.resolve_site_name(site, open_sites)
                    if matched:
                        site = matched
                except Exception:
                    pass

    # Find existing open incident -- match on site (and device if available)
    if device:
        existing = conn.execute("""
            SELECT * FROM incident_tracker
            WHERE ae_site_name=? AND ae_inverter_name=?
              AND status NOT IN ('CLOSED')
            ORDER BY created_at DESC LIMIT 1
        """, (site, device)).fetchone()
        if not existing:
            existing = conn.execute("""
                SELECT * FROM incident_tracker
                WHERE ae_site_name=? AND status NOT IN ('CLOSED')
                ORDER BY created_at DESC LIMIT 1
            """, (site,)).fetchone()
    else:
        existing = conn.execute("""
            SELECT * FROM incident_tracker
            WHERE ae_site_name=? AND status NOT IN ('CLOSED')
            ORDER BY created_at DESC LIMIT 1
        """, (site,)).fetchone()

    if existing:
        inc_id = existing["incident_id"]
        if not dry_run:
            conn.execute("""
                UPDATE incident_tracker
                SET updated_at = CURRENT_TIMESTAMP
                WHERE incident_id = ?
            """, (inc_id,))
            log_scan(conn, "ae_alert", msg_id, subject, "updated_incident",
                     incident_id=inc_id,
                     notes=f"Reminder: touched incident {inc_id} for site={site}")
        print(f"  [M] REMINDER {site[:35]} | {device or '?'[:28]} -> incident #{inc_id} touched")
    else:
        # No open incident -- log but don't create
        if not dry_run:
            log_scan(conn, "ae_alert", msg_id, subject, "skipped",
                     notes=f"Reminder: no open incident for site={site}")
        print(f"  [M] NO MATCH {site[:35]} | {device or '?'} -- no open incident")

# -- Stream A: AlsoEnergy Format B -- Alert Summary digest ---------------------
# Subject: "Stem PowerTrack(TM) Alert Summary for [M/D/YYYY] - [N] Active - [N] Alerts"
# Note: (TM) is a unicode char; match via regex (not string prefix) to handle it.
# Name field: "[Status]: [Description] at [Site Name]: [Device Name]"

RE_FMT_B_SUBJECT = re.compile(
    r"Stem PowerTrack.*Alert Summary for\s+([\d/]+)", re.IGNORECASE
)
# Format B Name field has two observed formats:
#   With status prefix:    "Active: Faults detected at Site: Device"
#   Without status prefix: "Faults detected at Site: Device"
# The regex captures (status_or_desc, desc_middle [opt], site, device).
# We use two patterns tried in order.
RE_FMT_B_NAME = re.compile(
    r"([^:]+):\s+(?:.+?\s+)?at\s+(.+?):\s+(.+)", re.IGNORECASE
)
RE_FMT_B_NAME_SIMPLE = re.compile(
    r".+?\s+at\s+(.+?):\s+(.+)", re.IGNORECASE
)

def _parse_format_b_rows(plain_body):
    """
    Parse lines from the alert summary body.
    Looks for lines with a leading integer ID and a Name field containing ' at '.
    Returns list of {row_id, alert_status, ae_site_name, ae_inverter_name, fault_details}.
    """
    rows = []
    for line in plain_body.split("\n"):
        # Normalise: collapse multiple spaces/tabs
        parts = re.split(r"\s{2,}|\t", line.strip())
        parts = [p.strip() for p in parts if p.strip()]
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        row_id = parts[0]
        # Find status token (Pending / Resolved / Active) -- usually last field
        status_token = None
        name_field   = None
        for p in reversed(parts):
            if p.lower() in ("pending", "resolved", "active"):
                status_token = p.capitalize()
                break
        for p in parts:
            if " at " in p and ":" in p:
                name_field = p
                break
        if not name_field:
            continue
        m = RE_FMT_B_NAME.match(name_field)
        if m:
            rows.append({
                "row_id":          row_id,
                "alert_status":    status_token or "Pending",
                "fault_details":   m.group(1).strip(),
                "ae_site_name":    m.group(2).strip(),
                "ae_inverter_name": m.group(3).strip(),
            })
        else:
            # Try simpler pattern (no status prefix)
            m2 = RE_FMT_B_NAME_SIMPLE.match(name_field)
            if m2:
                rows.append({
                    "row_id":           row_id,
                    "alert_status":     status_token or "Active",
                    "fault_details":    name_field,
                    "ae_site_name":     m2.group(1).strip(),
                    "ae_inverter_name": m2.group(2).strip(),
                })
    return rows

def _parse_format_b_html(html_body):
    """
    Parse Format B alert summary from HTML table (preferred over plain text).
    Looks for the 'Name' column which contains '[Status]: [Desc] at [Site]: [Device]'.
    Falls back to scanning any cell that matches the Name pattern.
    """
    rows = []
    tp = TableParser()
    tp.feed(html_body)
    if not tp.rows:
        return rows

    # Identify Name column from header row
    name_col   = None
    status_col = None
    for i, row in enumerate(tp.rows):
        row_lower = [c.lower().strip() for c in row]
        if "name" in row_lower:
            name_col = row_lower.index("name")
            for col in ("status", "state"):
                if col in row_lower:
                    status_col = row_lower.index(col)
                    break
            data_rows = tp.rows[i + 1:]
            break
    else:
        # No header found -- scan all rows for cells matching the Name pattern
        data_rows = tp.rows

    for row in data_rows:
        # If we know the name column, use it; otherwise scan every cell
        candidates = [row[name_col]] if (name_col is not None and len(row) > name_col) else row
        for cell in candidates:
            if " at " not in cell or ":" not in cell:
                continue
            nm = RE_FMT_B_NAME.match(cell)
            nm2 = None
            if not nm:
                nm2 = RE_FMT_B_NAME_SIMPLE.match(cell)
            if not nm and not nm2:
                continue
            # Determine status from explicit status column or Name field prefix
            status_token = "Active"
            if status_col is not None and len(row) > status_col:
                s = row[status_col].lower()
                if "resolved" in s:
                    status_token = "Resolved"
                elif "active" in s or "pending" in s:
                    status_token = "Active"
            elif nm:
                desc_prefix = nm.group(1).strip().lower()
                if "resolved" in desc_prefix or "cleared" in desc_prefix:
                    status_token = "Resolved"
            if nm:
                rows.append({
                    "row_id":           None,
                    "alert_status":     status_token,
                    "fault_details":    nm.group(1).strip(),
                    "ae_site_name":     nm.group(2).strip(),
                    "ae_inverter_name": nm.group(3).strip(),
                })
            else:
                rows.append({
                    "row_id":           None,
                    "alert_status":     status_token,
                    "fault_details":    cell,
                    "ae_site_name":     nm2.group(1).strip(),
                    "ae_inverter_name": nm2.group(2).strip(),
                })
            break  # one Name cell per row is enough
    return rows

def process_format_b(conn, msg_id, subject, plain_body, html_body, dry_run):
    if not RE_FMT_B_SUBJECT.search(subject):
        log_scan(conn, "ae_alert", msg_id, subject, "skipped",
                 notes="Format B subject not matched")
        return

    # Try HTML table first (most reliable), then fall back to plain-text parsing
    rows = _parse_format_b_html(html_body) if html_body.strip() else []
    if not rows:
        body_to_parse = plain_body if plain_body.strip() else strip_html_simple(html_body)
        rows = _parse_format_b_rows(body_to_parse)

    if not rows:
        log_scan(conn, "ae_alert", msg_id, subject, "skipped",
                 notes="Format B: no parseable rows")
        print(f"  [B] No parseable rows: {subject[:60]}")
        return

    resolved = active = created = 0

    for row in rows:
        site   = resolve_ae_site_name(conn, row["ae_site_name"])
        device = row["ae_inverter_name"]
        existing = find_open_incident(conn, site, device)

        if row["alert_status"].lower() == "resolved":
            if existing and existing["status"] not in ("CLOSED", "PENDING_CLOSEOUT"):
                if not dry_run:
                    transition(conn, existing, "alert_cleared")
                resolved += 1
                print(f"  [B] RESOLVED {site[:35]} | {device[:28]}")
        else:
            if existing:
                active += 1
                print(f"  [B] ACTIVE   {site[:35]} | {device[:28]} (tracked)")
            else:
                if not dry_run:
                    inc_id = create_incident(
                        conn, site, device, "inverter",
                        row["fault_details"], "Pending",
                        datetime.now().isoformat(), priority=None,
                    )
                    created += 1
                print(f"  [B] NEW      {site[:35]} | {device[:28]}")

    if not dry_run:
        log_scan(conn, "ae_alert", msg_id, subject, "updated_incident",
                 notes=f"Format B: {active} active, {created} created, {resolved} resolved")

# -- Stream C: Daily Performance Brief -- PRIMARY triage source ----------------
# Subject: "{daily_brief_subject_prefix} [MM-DD-YYYY]"

RE_BRIEF_SUBJECT = re.compile(
    r"Daily Inverter Performance Brief\s*\[?(\d{2}-\d{2}-\d{4})\]?",
    re.IGNORECASE
)

def _parse_brief_rows(plain_body, html_body):
    """
    Parse inverter rows from the daily brief.
    Expected columns: Name | Inverter ID | Inverter CF (%) | Local Site Avg (%) | Status
    (Updated 2026-05: was 4 cols, now 5 with Local Site Avg added)
    Returns list of {ae_site_name, ae_inverter_name, cf_pct, site_avg_pct, status}
    """
    results = []
    STATUS_VALUES = {"normal", "non-working", "underperforming"}

    def _parse_row(cols):
        """Parse a single row (list of cell strings) into a dict or None.
        Handles both 4-col (Name|Inverter|CF|Status) and 5-col
        (Name|Inverter|CF|SiteAvg|Status) daily brief formats.
        """
        if len(cols) < 4:
            return None

        # Normalise status column — it's always the last column
        status_raw = cols[-1].lower().strip()
        if status_raw not in STATUS_VALUES:
            return None

        site   = cols[0].strip()
        device = cols[1].strip()
        cf_raw = cols[2]

        # 5-col format: cols[3] = Site Avg, cols[4] = Status
        # 4-col format: cols[3] = Status (already captured above)
        if len(cols) >= 5:
            site_avg_raw = cols[3]
        else:
            site_avg_raw = None

        # Skip header rows
        if site.lower() in ("site name", "site", "name"):
            return None
        if device.lower() in ("inverter", "inverter id"):
            return None

        try:
            cf_pct = float(re.sub(r"[^0-9.]", "", cf_raw))
        except ValueError:
            # Unreadable CF is UNKNOWN, never 0.0 — 0.0 means "dead" downstream
            # and a parse failure is indistinguishable from a dead inverter.
            cf_pct = None
        try:
            site_avg_pct = float(re.sub(r"[^0-9.]", "", site_avg_raw)) if site_avg_raw else None
        except ValueError:
            site_avg_pct = None
        return {
            "ae_site_name":     site,
            "ae_inverter_name": device,
            "cf_pct":           cf_pct,
            "site_avg_pct":     site_avg_pct,
            "status":           status_raw,
        }

    # Try HTML table first (more reliable structure)
    if html_body.strip():
        tp = TableParser()
        tp.feed(html_body)
        for row in tp.rows:
            parsed = _parse_row(row)
            if parsed:
                results.append(parsed)

    # Fall back to plain text tab-separated parsing
    if not results and plain_body.strip():
        for line in plain_body.split("\n"):
            parts = [p.strip() for p in re.split(r"\t|  {2,}", line) if p.strip()]
            parsed = _parse_row(parts)
            if parsed:
                results.append(parsed)

    return results

def process_daily_brief(conn, msg_id, subject, plain_body, html_body, dry_run,
                        config=None, gmail_service=None):
    m = RE_BRIEF_SUBJECT.search(subject)
    if m:
        try:
            brief_date = datetime.strptime(m.group(1), "%m-%d-%Y").strftime("%Y-%m-%d")
        except ValueError:
            brief_date = datetime.now().strftime("%Y-%m-%d")
    else:
        brief_date = datetime.now().strftime("%Y-%m-%d")

    rows = _parse_brief_rows(plain_body, html_body)
    if not rows:
        print(f"  [C] (!) No parseable rows -- {subject[:60]}")
        log_scan(conn, "daily_brief", msg_id, subject, "skipped",
                 notes="No inverter rows parsed")
        return

    new_count      = 0
    updated_count  = 0
    closeout_count = 0
    normal_count   = 0
    unknown_count  = 0
    cf_persist_count = 0
    readings = []

    # Decontaminated per-site average for underperforming classification.
    # The brief's own "Local Site Avg" column includes 0-CF (non-working)
    # inverters — at Harborview that mean (22.29, over 7 inverters incl. 3
    # zeros) dropped the underperforming bar so low it masked real
    # underperformers. Unknowns (None) and non-working readings are excluded
    # so a dead inverter can never drag the comparison bar.
    brief_site_avgs: dict[str, list[float]] = {}
    for row in rows:
        _site = resolve_ae_site_name(conn, row["ae_site_name"])
        _cf = row.get("cf_pct")
        if _cf is not None and _cf >= (CF_NONPERFORMING if _AE_LIB_OK else _CF_NONPERFORMING):
            brief_site_avgs.setdefault(_site, []).append(_cf)
    _site_avg_computed = {s: sum(v) / len(v) for s, v in brief_site_avgs.items()}

    for row in rows:
        site   = resolve_ae_site_name(conn, row["ae_site_name"])
        device = row["ae_inverter_name"]
        status = row["status"].lower()
        cf_pct = row.get("cf_pct")
        site_avg_pct = _site_avg_computed.get(site, row.get("site_avg_pct"))

        # Re-classify using our own thresholds (the brief may say "normal" when
        # our CF_UNDERPERFORM_RATIO / CF_NONPERFORMING say otherwise)
        effective_status = _reclassify_status(status, cf_pct, site_avg_pct)

        # -- Feed the single CF writer (history + registry cache) ---------------
        reading = {
            "ae_site_name":     site,
            "ae_inverter_name": device,
            "cf_pct":           cf_pct,
            "status":           effective_status,
            "site_avg_cf_pct":  site_avg_pct,
            "hours_reported":   None,
            "energy_kwh":       None,
        }
        readings.append(reading)

        if effective_status == "unknown":
            unknown_count += 1
            print(f"  [C] UNKNOWN  {site[:35]} | {device[:28]} (no CF value — not a fault)")
            continue

        # The CF incident lifecycle lives in ONE shared helper used by both
        # feeds (brief + API) — without it, API-first precedence would silently
        # stop raising dispatch tickets. The helper writes; dry-run proves
        # nothing about SQL, so it is skipped here and only counted.
        if not dry_run:
            lc = run_cf_lifecycle_item(conn, f"brief_{device}", reading, brief_date,
                                       gmail_service=gmail_service)
            if lc is None:
                continue
            new_count += lc["new"]
            updated_count += lc["updated"]
            closeout_count += lc["closeout"]
            normal_count += lc["normal"]

    if not dry_run and readings:
        res = ingest_inverter_day(conn, brief_date, readings, source="brief")
        cf_persist_count = res["updated"]

    if not dry_run:
        log_scan(conn, "daily_brief", msg_id, subject, "updated_incident",
                 notes=(f"Brief {brief_date}: {new_count} new, {updated_count} updated, "
                        f"{closeout_count} closeout signals, {normal_count} normal, "
                        f"{cf_persist_count} CF persisted, {unknown_count} unknown"))

    print(f"  [C] {brief_date}: {new_count} new | {updated_count} updated | "
          f"{closeout_count} closeout advisory | {normal_count} normal | "
          f"{cf_persist_count} CF persisted | {unknown_count} unknown")

# -- Stream D: CF Excel -- Sun hours computation --------------------------------
# Subject: "Inverter Capacity Factors - [Date or date range]"

RE_CF_SUBJECT = re.compile(r"Inverter Capacity Factors\s*[--]\s*(.+)", re.IGNORECASE)

def _compute_sun_hours(wb, threshold_pct=1.0):
    """
    Parse the stacked-block CF Excel. Returns:
    {ae_site_name: {avg_cf_pct, max_cf_pct, min_cf_pct, sun_hours, inverter_count}}
    """
    ws = wb.active
    all_rows = list(ws.iter_rows(values_only=True))
    results = {}

    i = 0
    while i < len(all_rows):
        row = all_rows[i]
        # Block header: col A = "Timestamp", col B = site name string
        if row[0] == "Timestamp" and row[1] and isinstance(row[1], str):
            site_name = row[1]
            if i + 1 >= len(all_rows):
                break
            inv_row = all_rows[i + 1]
            inv_count = sum(1 for v in inv_row[1:] if v and isinstance(v, str))

            # Skip header row, inverter-name row, units row -> data starts at i+3
            hourly_avgs = []
            all_cf_vals = []
            j = i + 3
            while j < len(all_rows) and all_rows[j][0] is not None:
                hrow = all_rows[j]
                vals = [v for v in hrow[1: inv_count + 1]
                        if v is not None and isinstance(v, (int, float))]
                if vals:
                    avg = sum(vals) / len(vals)
                    hourly_avgs.append(avg)
                    all_cf_vals.extend(vals)
                j += 1

            if hourly_avgs:
                results[site_name] = {
                    "avg_cf_pct":     sum(all_cf_vals) / len(all_cf_vals),
                    "max_cf_pct":     max(all_cf_vals),
                    "min_cf_pct":     min(all_cf_vals),
                    "sun_hours":      sum(1 for a in hourly_avgs if a > threshold_pct),
                    "inverter_count": inv_count,
                }
            i = j
        else:
            i += 1

    return results

def process_cf_excel(service, conn, msg, config, dry_run):
    msg_id  = msg.message_id
    subject = get_subject(msg)

    m = RE_CF_SUBJECT.search(subject)
    if not m:
        log_scan(conn, "cf_csv", msg_id, subject, "skipped",
                 notes="CF Excel subject not matched")
        return

    # Extract first date from the subject string
    date_part = m.group(1).strip()
    report_date = None
    for pat, fmt in [(r"(\d{4}-\d{2}-\d{2})", "%Y-%m-%d"),
                     (r"(\d{1,2}/\d{1,2}/\d{4})", "%m/%d/%Y")]:
        dm = re.search(pat, date_part)
        if dm:
            try:
                report_date = datetime.strptime(dm.group(1), fmt).strftime("%Y-%m-%d")
                break
            except ValueError:
                continue
    if not report_date:
        report_date = datetime.now().strftime("%Y-%m-%d")

    fname, xlsx_bytes = get_attachment_xlsx(service, msg_id)
    if not xlsx_bytes:
        log_scan(conn, "cf_csv", msg_id, subject, "error",
                 notes="No .xlsx attachment found")
        print(f"  [D] (!) No attachment: {subject[:60]}")
        return

    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    threshold = config["thresholds"]["sun_hours_productive_cf_threshold_pct"]
    site_data = _compute_sun_hours(wb, threshold)

    inserted = 0
    for site_name, data in site_data.items():
        print(f"  [D] {site_name[:42]:42s} | {data['sun_hours']:4.1f} sun hrs "
              f"| avg CF {data['avg_cf_pct']:5.1f}%")
        if not dry_run:
            conn.execute("""
                INSERT INTO cf_daily_summary
                    (ae_site_name, report_date, avg_cf_pct, max_cf_pct, min_cf_pct,
                     sun_hours, inverter_count, source_file,
                     energy_kwh, inverters_reporting)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(ae_site_name, report_date) DO UPDATE SET
                    avg_cf_pct    = excluded.avg_cf_pct,
                    max_cf_pct    = excluded.max_cf_pct,
                    min_cf_pct    = excluded.min_cf_pct,
                    sun_hours     = excluded.sun_hours,
                    inverter_count = excluded.inverter_count,
                    source_file   = excluded.source_file,
                    energy_kwh    = excluded.energy_kwh,
                    inverters_reporting = excluded.inverters_reporting
            """, (site_name, report_date,
                  data["avg_cf_pct"], data["max_cf_pct"], data["min_cf_pct"],
                  data["sun_hours"], data["inverter_count"], fname,
                  # The Excel feed carries no per-inverter energy or reporting
                  # count: NULL = "not recorded", which the KPI job treats as
                  # unverifiable coverage rather than complete.
                  data.get("energy_kwh"), data.get("inverters_reporting")))
            inserted += 1

    if not dry_run:
        log_scan(conn, "cf_csv", msg_id, subject, "updated_incident",
                 notes=f"CF Excel {report_date}: {inserted} sites, threshold={threshold}%")
    print(f"  [D] {len(site_data)} sites processed for {report_date}")

# -- AlsoEnergy Alerts API pathway --------------------------------------------

# Alert code → priority / device type mapping
_ALERT_CODE_DEVICE_TYPE = {
    418: "SMA Inverter",
    491: "SolarEdge Inverter",
    614: "Rule Tool",
}

def _alert_priority(alert_code, alert_impact) -> str | None:
    """Map AE alert code + impact score to incident priority."""
    try:
        code = int(alert_code)
    except (TypeError, ValueError):
        code = 0
    try:
        impact = float(alert_impact)
    except (TypeError, ValueError):
        impact = 0
    # Hardware faults → always HIGH_PRIORITY regardless of impact score
    # (Code 418 AFCI arc faults can show alertImpact=0 but are fire-safety-critical)
    if code in (418, 491):
        return "HIGH_PRIORITY"
    # Rule Tool: high impact = HIGH_PRIORITY; low impact = BATCH
    if code == 614 and impact >= 100:
        return "HIGH_PRIORITY"
    return "BATCH"

def _alert_device_type(alert_code) -> str:
    try:
        return _ALERT_CODE_DEVICE_TYPE.get(int(alert_code), f"Code-{alert_code}")
    except (TypeError, ValueError):
        return str(alert_code)

def _incident_site_polled(inc, ok_site_ids, ok_site_names) -> bool:
    """Was this ticket's site actually asked in this run's alerts fetch?

    Decided by the site's AlsoEnergy numeric id when the ticket has one,
    otherwise by its resolved site name. A ticket whose site cannot be tied to
    a polled site is NOT reconciled: "absent from the answer" only means
    "cleared" for a site that answered.
    """
    num = _row_get(inc, "ae_site_numeric_id")
    if num is not None:
        try:
            return int(num) in ok_site_ids
        except (TypeError, ValueError):
            pass
    name = _row_get(inc, "ae_site_name")
    return bool(name) and str(name).lower() in ok_site_names

def process_alerts_api(conn, config, dry_run):
    """
    Fetch all open alerts from the AlsoEnergy REST API and reconcile with
    incident_tracker.

    Three operations per run:
      1. NEW    — alert not in DB → create incident
      2. ENRICH — alert already tracked → update ae_alert_id / hw IDs / priority
                  (and clear ae_normal_at: the alert is open right now)
      3. CLEAR  — incident has ae_alert_id no longer in API response → set ae_normal_at,
                  but ONLY for sites the fetch actually polled. A site whose
                  alerts request failed is unknown, not clear.
    """
    if not _AE_LIB_OK:
        print("  [AE API] ae_lib not available — skipping (install aiohttp)")
        HEALTH.degraded("AE alerts API unavailable: aiohttp/ae_lib not importable")
        return

    try:
        username, password = _load_ae_credentials(config)
    except RuntimeError as exc:
        print(f"  [AE API] (!) Credentials: {exc}")
        HEALTH.degraded(f"AE alerts not fetched: credentials: {exc}")
        return

    try:
        all_alerts, elapsed = asyncio.run(fetch_open_alerts(username, password))
    except Exception as exc:
        print(f"  [AE API] (!) Fetch failed: {exc}")
        HEALTH.degraded(f"AE alerts fetch failed: {type(exc).__name__}: {exc}")
        return

    print(f"  [AE API] {len(all_alerts)} open alert(s) in {elapsed:.1f}s")

    # Which sites answered. A plain list (an older client) only proves the sites
    # that returned an alert, which is the conservative reading.
    ok_site_ids = getattr(all_alerts, "ok_sites", None)
    if ok_site_ids is None:
        ok_site_ids = {a["site_id"] for a in all_alerts}
    failed_sites = getattr(all_alerts, "failed_sites", None) or {}
    ok_site_ids = set(ok_site_ids)
    ok_site_names = {str(a["site_name"]).lower() for a in all_alerts}
    for sid in ok_site_ids:
        nm = _SITE_NAMES.get(sid)
        if nm:
            ok_site_names.add(str(nm).lower())
    if failed_sites:
        HEALTH.degraded(
            f"AE alerts: {len(failed_sites)} site(s) could not be polled "
            f"({', '.join(str(k) for k in sorted(failed_sites)[:6])}); their tickets "
            "were not reconciled")
        for sid, why in sorted(failed_sites.items()):
            print(f"  [AE API] (!) site {sid} alerts NOT polled: {why[:120]}")

    # Set of alert IDs currently open in PowerTrack (for reconciliation in step 3)
    api_alert_ids = {a["alert_id"] for a in all_alerts if a["alert_id"]}

    new_count = enriched_count = cleared_count = 0

    # -- Step 1 + 2: process each current API alert ----------------------------
    for alert in all_alerts:
        ae_site_name     = resolve_ae_site_name(conn, alert["site_name"])
        ae_inverter_name = alert["device_description"] or "Unknown"
        alert_id         = alert["alert_id"]
        priority         = _alert_priority(alert["alert_code"], alert["alert_impact"])
        dur_str          = f"{alert['duration_hrs']}h" if alert["duration_hrs"] else None

        # Tier 0: exact alert_id already in DB (fastest)
        existing = None
        if alert_id:
            existing = conn.execute("""
                SELECT * FROM incident_tracker
                WHERE ae_alert_id=? AND status NOT IN ('CLOSED')
                ORDER BY created_at DESC LIMIT 1
            """, (alert_id,)).fetchone()

        # Tiers 1-4: site + device fuzzy match
        if not existing:
            existing = find_open_incident(conn, ae_site_name, ae_inverter_name)

        if existing:
            if not dry_run:
                enrich_incident(conn, existing["incident_id"], signal="alert_seen",
                    ae_alert_id         = alert_id or None,
                    ae_site_numeric_id  = str(alert["site_id"]),
                    ae_hardware_numeric_id = alert["device_id"] or None,
                    ae_device_type      = _alert_device_type(alert["alert_code"]),
                    priority            = priority or existing["priority"],
                    duration_at_detection = dur_str,
                )
            enriched_count += 1
            print(f"  [API-A] ENRICH  {ae_site_name[:35]} | {ae_inverter_name[:28]}")
        else:
            fault_type    = alert["alert_description"] or f"Code {alert['alert_code']}"
            fault_details = (
                f"Code {alert['alert_code']}: {alert['alert_description']}; "
                f"impact={alert['alert_impact']}"
            )
            if not dry_run:
                inc_id = create_incident(
                    conn, ae_site_name, ae_inverter_name,
                    "inverter",
                    fault_type,
                    fault_details,
                    alert["fired_at"] or datetime.now().isoformat(),
                    priority         = priority,
                    duration         = dur_str,
                    ae_alert_id      = alert_id or None,
                    ae_site_numeric_id      = str(alert["site_id"]),
                    ae_hardware_numeric_id  = alert["device_id"] or None,
                    ae_device_type   = _alert_device_type(alert["alert_code"]),
                )
                log_scan(conn, "ae_api_alert",
                         f"api:alert:{alert_id}",
                         f"Alert {alert_id} @ {ae_site_name}",
                         "new_incident", incident_id=inc_id,
                         notes=f"Code {alert['alert_code']}: {alert['alert_description']}")
            new_count += 1
            print(f"  [API-A] NEW     {ae_site_name[:35]} | {ae_inverter_name[:28]} "
                  f"[{alert['alert_code']}] {dur_str or '?'}")

    # -- Step 3: reconcile — alerts gone from the API at sites that ANSWERED -----
    # Only reconcile incidents that were originally linked to an API alert_id.
    open_tracked = conn.execute("""
        SELECT incident_id, ae_alert_id, ae_site_name, ae_inverter_name,
               ae_site_numeric_id
        FROM incident_tracker
        WHERE ae_alert_id IS NOT NULL
          AND status NOT IN ('CLOSED')
          AND ae_normal_at IS NULL
    """).fetchall()

    for inc in open_tracked:
        if inc["ae_alert_id"] in api_alert_ids:
            continue
        if not _incident_site_polled(inc, ok_site_ids, ok_site_names):
            print(f"  [API-A] SKIP    {inc['ae_site_name'][:35]} | "
                  f"{inc['ae_inverter_name'][:28]} (site not polled — alert state unknown)")
            continue
        if not dry_run:
            transition(conn, inc, "alert_cleared")
        cleared_count += 1
        print(f"  [API-A] CLEARED {inc['ae_site_name'][:35]} | "
              f"{inc['ae_inverter_name'][:28]} "
              f"(alert {inc['ae_alert_id']} no longer open)")

    if not dry_run:
        log_scan(conn, "ae_api_alert",
                 f"api:sweep:{datetime.now().date()}",
                 f"API Alert Sweep {datetime.now().date()}",
                 "updated_incident",
                 notes=(f"API: {new_count} new, {enriched_count} enriched, "
                        f"{cleared_count} cleared, {len(failed_sites)} site(s) not polled"))

    print(f"  [AE API] Done: {new_count} new | {enriched_count} enriched | "
          f"{cleared_count} cleared")

# -- AlsoEnergy CF API pathway ------------------------------------------------

def _load_ae_credentials(config):
    """Load AlsoEnergy credentials: env vars > local file."""
    username = os.environ.get("AE_USERNAME", "")
    password = os.environ.get("AE_PASSWORD", "")
    if username and password:
        return username, password
    creds_rel = config.get("ae_credentials_file", "credentials/ae-credentials.json")
    creds_path = os.path.join(REPO_ROOT, creds_rel)
    if os.path.exists(creds_path):
        with open(creds_path, encoding="utf-8") as f:
            creds = json.load(f)
        return creds["username"], creds["password"]
    raise RuntimeError(
        "AlsoEnergy credentials not found. "
        "Set AE_USERNAME/AE_PASSWORD env vars or create credentials/ae-credentials.json"
    )

def _energy_hours_from_hourly(hourly_vals, rated_kw):
    """Recover (energy_kwh, hours_reported) from ae_lib hourly CF values.

    Each hourly value is (kWh_in_hour / rated_kw) * 100 computed by
    fetch_hourly_cf against ITS rated_kw, so summing cf*rated/100 inverts
    the transform exactly — whatever rating ae_lib extracted. None bins
    (night / data gap / clamped catch-up) carry no energy and are excluded
    from both numbers.

    Returns (None, None) when nothing is readable, never (0.0, 0).
    """
    non_none = [v for v in (hourly_vals or []) if v is not None]
    if not non_none:
        return None, None
    if not rated_kw or rated_kw <= 0:
        return None, len(non_none)
    return sum(non_none) * rated_kw / 100.0, len(non_none)

def _registry_rated_fallback(conn):
    """Callable(inverter_dict) -> registry nameplate kW, for an inverter whose
    API config carried no rating (its CF is None every day without a divisor)."""
    try:
        rows = conn.execute(
            "SELECT ae_site_name, ae_inverter_name, rated_kw FROM inverter_registry "
            "WHERE rated_kw IS NOT NULL AND rated_kw > 0").fetchall()
    except Exception:
        return None
    by_key = {}
    for r in rows:
        by_key[(str(r["ae_site_name"]).lower(), _norm_inv_name(r["ae_inverter_name"]))] = r["rated_kw"]

    def _lookup(inv):
        site = _SITE_NAMES.get(inv.get("siteId"), "")
        return by_key.get((str(site).lower(), _norm_inv_name(inv.get("name", ""))))
    return _lookup

def _expected_cf_sites(conn):
    """Registry site names AlsoEnergy is expected to serve. A registry site that
    matches no live AE site is not ours to poll and never counts as missing."""
    try:
        rows = conn.execute(
            "SELECT DISTINCT ae_site_name FROM inverter_registry").fetchall()
    except Exception:
        return []
    live = {str(n).lower() for n in _SITE_NAMES.values()}
    return sorted(r["ae_site_name"] for r in rows
                  if str(r["ae_site_name"]).lower() in live)

def _missing_cf_sites(conn, site_data, failed_sites):
    """Sites expected from the feed with no CF in this result (sorted names)."""
    present = {str(n).lower() for n in site_data}
    missing = {n for n in _expected_cf_sites(conn) if n.lower() not in present}
    for sid in failed_sites:
        nm = _SITE_NAMES.get(sid)
        if nm and nm.lower() not in present:
            missing.add(nm)
    return sorted(missing)

def _sites_without_api_rows(conn, target_date):
    """Expected sites with no API-sourced history row on ``target_date``.
    This is the per-SITE gate: a date is complete only when every expected site
    has a row, so a partial fetch is retried instead of being skipped forever."""
    try:
        rows = conn.execute(
            "SELECT DISTINCT ae_site_name FROM inverter_cf_daily "
            "WHERE report_date = ? AND source IN ('api', 'backfill_bindata')",
            (target_date,)).fetchall()
    except Exception:
        return []
    have = {str(r["ae_site_name"]).lower() for r in rows}
    return [n for n in _expected_cf_sites(conn) if n.lower() not in have]

def process_cf_api(conn, config, target_date, dry_run, gmail_service=None):
    """
    Fetch hourly CF from AlsoEnergy API and UPSERT into cf_daily_summary.
    Mirrors process_cf_excel() output exactly — same columns, same SQL.

    Returns a dict, never None, so the feed-precedence caller can distinguish
    "API successful" from "API failed, use the brief". On failure the error is
    the exception text; the caller logs it loudly (this used to fail silently
    and the daily-brief values stood unchallenged — the Harborview incident).
    """
    import asyncio
    if not _AE_LIB_OK:
        return {"ok": False, "error": "ae_lib not available (install aiohttp)"}

    print(f"  [CF API] Fetching hourly CF for {target_date} ...")
    try:
        username, password = _load_ae_credentials(config)
    except RuntimeError as exc:
        print(f"  [CF API] (!) Credentials error: {exc}")
        return {"ok": False, "error": str(exc)}

    try:
        inverters, hourly_cf, elapsed = asyncio.run(
            fetch_hourly_cf(target_date, username, password,
                            rated_fallback=_registry_rated_fallback(conn))
        )
    except Exception as exc:
        print(f"  [CF API] (!) API fetch failed: {exc}")
        return {"ok": False, "error": str(exc)}

    threshold = config["thresholds"]["sun_hours_productive_cf_threshold_pct"]
    site_data = compute_cf_daily_summary(inverters, hourly_cf, target_date, threshold)

    # A partial day is not a complete one. Compare the sites the registry
    # expects AlsoEnergy to serve with the sites present in the result; a site
    # that failed discovery/BinData or returned no reading at all is MISSING.
    missing_sites = _missing_cf_sites(
        conn, site_data, getattr(inverters, "failed_sites", None) or {})
    if missing_sites:
        print(f"  [CF API] (!) {len(missing_sites)} site(s) have NO CF for "
              f"{target_date}: {', '.join(missing_sites[:8])}")

    print(f"  [CF API] {len(site_data)} sites computed in {elapsed:.1f}s")
    inserted = 0
    for site_name, data in site_data.items():
        print(f"  [CF API] {site_name[:42]:42s} | {data['sun_hours']:4.1f} sun hrs "
              f"| avg CF {data['avg_cf_pct']:5.1f}%")
        if not dry_run:
            conn.execute("""
                INSERT INTO cf_daily_summary
                    (ae_site_name, report_date, avg_cf_pct, max_cf_pct, min_cf_pct,
                     sun_hours, inverter_count, source_file,
                     energy_kwh, inverters_reporting)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(ae_site_name, report_date) DO UPDATE SET
                    avg_cf_pct    = excluded.avg_cf_pct,
                    max_cf_pct    = excluded.max_cf_pct,
                    min_cf_pct    = excluded.min_cf_pct,
                    sun_hours     = excluded.sun_hours,
                    inverter_count = excluded.inverter_count,
                    source_file   = excluded.source_file,
                    energy_kwh    = excluded.energy_kwh,
                    inverters_reporting = excluded.inverters_reporting
            """, (site_name, target_date,
                  data["avg_cf_pct"], data["max_cf_pct"], data["min_cf_pct"],
                  data["sun_hours"], data["inverter_count"],
                  f"api:{target_date}",
                  data.get("energy_kwh"), data.get("inverters_reporting")))
            inserted += 1

    # -- Per-inverter CF classification and single-writer history/cache update --
    inv_updated = inv_non_working = inv_underperf = inv_normal = inv_no_match = 0
    if not dry_run and inverters and hourly_cf:
        # Compute per-inverter daily CF (average of non-None hourly values)
        cf_data = {}
        for hw_id, hourly_vals in hourly_cf.items():
            non_none = [v for v in hourly_vals if v is not None]
            # An inverter with no readable hour is UNKNOWN — never 0.0.
            cf_data[hw_id] = (sum(non_none) / len(non_none)) if non_none else None

        classified = classify_inverters(inverters, cf_data)

        readings = []
        for cls_inv in classified:
            api_site = cls_inv.get("site_name", "")
            api_name = cls_inv.get("name", "")
            cf_pct   = cls_inv.get("cf_pct")
            site_avg = cls_inv.get("site_avg_cf", 0.0)
            api_status = cls_inv.get("api_status", "Normal").lower()
            resolved_site = resolve_ae_site_name(conn, api_site)
            rated_api = cls_inv.get("ratedKw")
            energy_kwh, hours_reported = _energy_hours_from_hourly(
                hourly_cf.get(cls_inv.get("hardwareId")), rated_api)
            readings.append({
                "ae_site_name":     resolved_site,
                "ae_inverter_name": api_name,
                "cf_pct":           cf_pct,
                "status":           api_status,
                "site_avg_cf_pct":  site_avg,
                "hours_reported":   hours_reported,
                "energy_kwh":       energy_kwh,
                "rated_kw":         rated_api,
            })

        res = ingest_inverter_day(conn, target_date, readings, source="api")
        inv_updated  = res["updated"]
        inv_no_match = res["no_match"]
        inv_non_working = sum(1 for c in classified if str(c.get("api_status", "")).lower() == "non-working")
        inv_underperf   = sum(1 for c in classified if str(c.get("api_status", "")).lower() == "underperforming")
        inv_normal      = sum(1 for c in classified if str(c.get("api_status", "")).lower() == "normal")
        # CF-API path now runs the SAME incident lifecycle as the brief —
        # without this, API-first precedence would silently stop raising
        # dispatch tickets for dead/underperforming inverters. (This whole
        # block is already gated on `not dry_run` above.)
        for reading in readings:
            # One reading's failure must not abort the rest of the day (nor, on
            # Postgres, poison the transaction): SAVEPOINT per inverter.
            run_cf_lifecycle_item(conn, f"cf_{reading['ae_inverter_name']}",
                                  reading, target_date, gmail_service=gmail_service)

    if not dry_run:
        log_scan(conn, "cf_csv", f"api:{target_date}", f"CF API {target_date}",
                 "updated_incident",
                 notes=f"CF API {target_date}: {inserted} sites, {inv_updated} inverters updated, "
                       f"{inv_non_working} non-working, {inv_underperf} underperforming, "
                       f"{inv_no_match} no match")
    print(f"  [CF API] {inserted} sites | {inv_updated} inverters updated "
          f"({inv_non_working} non-working, {inv_underperf} underperforming, "
          f"{inv_normal} normal, {inv_no_match} no match)")
    return {"ok": True, "date": target_date, "sites": inserted,
            "inverters_updated": inv_updated,
            "missing_sites": missing_sites, "partial": bool(missing_sites)}

# -- Report date and catch-up ---------------------------------------------------

def _tenant_today(now=None):
    """Today's date in the TENANT's timezone (company-profile.json -> timezone).

    ``datetime.now().date()`` in a UTC container is already tomorrow for an
    evening Pacific run, so "yesterday" was today: a PARTIAL day got ingested and
    stamped done (the per-date gate then refused to refetch it). Falls back to
    the machine's local date only when no valid zone is configured.
    """
    from zoneinfo import ZoneInfo
    tzname = ""
    try:
        from core.config_loader import get_config
        prof = get_config("company-profile") or {}
        tzname = (prof.get("timezone") or prof.get("time_zone") or "").strip()
    except Exception:
        tzname = ""
    try:
        zone = ZoneInfo(tzname) if tzname and "CHANGE_ME" not in tzname else None
    except Exception:
        zone = None
    now = now or datetime.now(ZoneInfo("UTC"))
    if now.tzinfo is None:
        now = now.replace(tzinfo=ZoneInfo("UTC"))
    return (now.astimezone(zone) if zone else now.astimezone()).date()

MAX_CATCHUP_DAYS = 7

def _dates_to_fetch(conn, today, days):
    """Report dates to ingest, OLDEST FIRST (streak logic reads prior days).

    The ``--days`` window, plus every date since the last API-sourced row, plus
    every date in that same window that is missing an expected site — all
    bounded at ``MAX_CATCHUP_DAYS`` back from yesterday. A missed run used to
    lose its day for good, because the next run fetched only its own
    "yesterday"; a PARTIAL day was lost the same way. From 2026-11-12 an
    AlsoEnergy concurrency limit cut each day to under half the sites, and the next
    run, seeing a newer API row, never looked back: ``_run_cf_for_date``
    refetches a gap only for a date it is handed. A site AlsoEnergy serves no
    data for at all keeps its dates in the window until they age out.
    """
    wanted = {(today - timedelta(days=k)) for k in range(1, max(days, 1) + 1)}
    yesterday = today - timedelta(days=1)
    floor = yesterday - timedelta(days=MAX_CATCHUP_DAYS - 1)
    d = floor
    while d <= yesterday:
        if d not in wanted and _sites_without_api_rows(conn, d.strftime("%Y-%m-%d")):
            wanted.add(d)
        d += timedelta(days=1)
    try:
        row = conn.execute(
            "SELECT MAX(report_date) AS d FROM inverter_cf_daily "
            "WHERE source IN ('api', 'backfill_bindata')").fetchone()
        last = row["d"] if row else None
    except Exception:
        last = None
    if last:
        last_d = datetime.strptime(str(last)[:10], "%Y-%m-%d").date()
        d = max(last_d + timedelta(days=1), floor)
        while d <= yesterday:
            wanted.add(d)
            d += timedelta(days=1)
    return sorted(wanted)

# -- Main ----------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="O&M -- Parse AlsoEnergy emails + daily brief + CF Excel"
    )
    parser.add_argument("--days", type=int, default=1,
                        help="Look back N days (default: 1)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Parse only -- no DB writes")
    parser.add_argument("--force", action="store_true",
                        help="Force re-fetch CF data even if already in cf_daily_summary")
    args = parser.parse_args()

    print("=" * 72)
    print(f"  O&M -- Email Parser {'[DRY RUN]' if args.dry_run else ''}")
    print(f"  Look-back: {args.days} day(s)   {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print("=" * 72)

    config   = load_config()
    _THRESHOLDS.clear()
    _THRESHOLDS.update(config.get("thresholds") or {})
    streams  = config["email"]["streams"]
    # A structured window, not an `after:` operator — see the two email
    # pathways below (W11 review fix, 2026-08-12).
    after_dt = (datetime.now() - timedelta(days=args.days)).strftime("%Y/%m/%d")

    service = get_gmail_service(config)
    conn    = open_db()

    # -- 1. AE alerts (API or email) ------------------------------------------
    alerts_source = config.get("alerts_data_source", "api")
    print(f"\n[1/3] AE alerts  source: {alerts_source}")

    if alerts_source == "api":
        process_alerts_api(conn, config, args.dry_run)
        # Commit the alerts pass on its own: a failure later in the CF/draft
        # stage must not discard the day's alert tickets.
        if not args.dry_run:
            conn.commit()
    else:
        # Email pathway. W11 review fix: this built `label:X from:Y after:Z` as
        # one Gmail query string. `label:` and `after:` do not exist on Graph —
        # a work queue keyed off a raw `label:` string is the exact shape
        # CLAUDE.md forbids — so the whole alert scan returned zero rows in
        # silence on Outlook. Both are structured parameters now.
        ae_cfg   = streams["ae_alerts"]
        ae_label = ae_cfg["label"]
        ae_q     = f'from:{ae_cfg["sender"]}'
        print(f"  Mail query: {ae_q} | label={ae_label} | after={after_dt}")

        ae_msgs = search_messages(service, ae_q, max_results=200,
                                  labels=[ae_label], after=after_dt)
        print(f"  Found: {len(ae_msgs)} messages")

        for ref in ae_msgs:
            msg_id = ref["id"]
            if already_processed(conn, msg_id):
                continue
            msg = get_message(service, msg_id)
            subj = get_subject(msg)
            plain, html = decode_body(msg)

            subj_lower = subj.lower()
            if subj.startswith(ae_cfg["format_a_subject_prefix"]):
                process_format_a(conn, msg_id, subj, plain, args.dry_run)
            elif RE_FMT_B_SUBJECT.search(subj):
                process_format_b(conn, msg_id, subj, plain, html, args.dry_run)
            elif subj_lower.startswith("resolved:"):
                process_resolved(conn, msg_id, subj, args.dry_run)
            elif subj_lower.startswith("reminder:"):
                process_reminder(conn, msg_id, subj, args.dry_run)
            else:
                # Gemini fallback
                llm_handled = False
                if _LLM_OK:
                    try:
                        parsed = _oh.parse_ae_subject(subj)
                        if parsed and parsed.get("action") in ("detected", "resolved", "reminder"):
                            action   = parsed["action"]
                            site_raw = (parsed.get("ae_site_name") or "").strip()
                            dev_raw  = (parsed.get("ae_device_name") or "").strip() or None
                            if site_raw:
                                print(f"  -> Gemini parsed ({action}): site={site_raw!r} device={dev_raw!r}")
                                if action == "detected":
                                    existing = find_open_incident(conn, site_raw, dev_raw or "Unknown")
                                    if existing:
                                        if not args.dry_run:
                                            log_scan(conn, "ae_alert", msg_id, subj, "updated_incident",
                                                     incident_id=existing["incident_id"],
                                                     notes="Gemini fallback: detected/enriched")
                                        print(f"  [Gemini] ENRICH  {site_raw[:35]} | {(dev_raw or 'Unknown')[:25]}")
                                    else:
                                        if not args.dry_run:
                                            inc_id = create_incident(
                                                conn, site_raw, dev_raw or "Unknown",
                                                "inverter", "Unknown fault",
                                                "Parsed via Gemini fallback",
                                                datetime.now().isoformat(),
                                                priority=None,
                                            )
                                            log_scan(conn, "ae_alert", msg_id, subj, "new_incident",
                                                     incident_id=inc_id,
                                                     notes="Gemini fallback: new incident")
                                        print(f"  [Gemini] NEW     {site_raw[:35]} | {(dev_raw or 'Unknown')[:25]}")
                                elif action in ("resolved", "reminder"):
                                    rows = []
                                    if dev_raw:
                                        rows = conn.execute(
                                            "SELECT * FROM incident_tracker "
                                            "WHERE ae_site_name=? AND ae_inverter_name=? "
                                            "AND status NOT IN ('CLOSED') "
                                            "ORDER BY created_at DESC",
                                            (site_raw, dev_raw)
                                        ).fetchall()
                                    if not rows:
                                        rows = conn.execute(
                                            "SELECT * FROM incident_tracker "
                                            "WHERE ae_site_name=? AND status NOT IN ('CLOSED') "
                                            "ORDER BY created_at DESC",
                                            (site_raw,)
                                        ).fetchall()
                                    if rows and not args.dry_run:
                                        # A "reminder" says the alert is STILL open;
                                        # only "resolved" clears ae_normal_at's wait.
                                        for row in rows:
                                            transition(conn, row, "alert_cleared"
                                                       if action == "resolved" else "alert_seen")
                                        log_scan(conn, "ae_alert", msg_id, subj, "processed",
                                                 notes=f"Gemini fallback: {action}, {len(rows)} incident(s) updated")
                                        print(f"  [Gemini] {action.upper()}: {site_raw[:35]} -- {len(rows)} incident(s)")
                                    elif not rows:
                                        log_scan(conn, "ae_alert", msg_id, subj, "no_match",
                                                 notes=f"Gemini fallback: {action}, no open incident found")
                                        print(f"  [Gemini] {action.upper()} NO MATCH: {site_raw[:35]}")
                                llm_handled = True
                    except Exception as exc:
                        print(f"  -> Gemini fallback error: {exc}")

                if not llm_handled:
                    print(f"  -> skip (unknown format): {subj[:65]}")
                    log_scan(conn, "ae_alert", msg_id, subj, "skipped",
                             notes="Subject prefix not matched")

    # -- 2. CF data: API primary, brief is a fallback -------------------------
    # The daily-brief email used to run unconditionally BEFORE the API and
    # co-write inverter_registry, and the API skipped any date with a
    # cf_daily_summary row — so on a rerun the brief's values stood
    # unchallenged (the Harborview zeros). The brief now runs ONLY when the API
    # fetch for a date fails; on success it is never queried. The skip gate is
    # measured on inverter_cf_daily provenance (api-family rows), not on the
    # site-level summary's existence.
    cf_source = config.get("cf_data_source", "api")
    print(f"\n[2/2] CF data  source: {cf_source}")

    if cf_source == "api":
        today = _tenant_today()
        for target in _dates_to_fetch(conn, today, args.days):
            target_date = target.strftime("%Y-%m-%d")
            try:
                summary = _run_cf_for_date(conn, config, service, target_date,
                                           args.dry_run, force=args.force)
            except Exception as exc:
                # One date failing must not lose the others (or the alerts).
                if not args.dry_run:
                    conn.rollback()
                HEALTH.fail(f"CF {target_date}: {type(exc).__name__}: {exc}")
                print(f"  -> {target_date}: FAILED {type(exc).__name__}: {exc}")
                continue
            # Commit each date as it completes.
            if not args.dry_run:
                conn.commit()
            print(f"  -> {target_date}: {summary['status']}")
    else:
        # Email pathway. W11 review fix: `has:attachment` and `after:` are
        # Gmail-only operators and returned zero rows in silence on Outlook.
        cf_cfg = streams["cf_csv"]
        cf_q   = f'subject:"{cf_cfg["subject_prefix"]}"'
        print(f"  Mail query: {cf_q} | has_attachments=True | after={after_dt}")
        cf_msgs = search_messages(service, cf_q, max_results=10,
                                  has_attachments=True, after=after_dt)
        print(f"  Found: {len(cf_msgs)} messages")
        for ref in cf_msgs:
            msg_id = ref["id"]
            if already_processed(conn, msg_id):
                print("  -> skip (already processed)")
                continue
            msg = get_message(service, msg_id)
            process_cf_excel(service, conn, msg, config, args.dry_run)

    # -- Open incident summary -------------------------------------------------
    print("\n-- Open incidents ---------------------------------------------------")
    rows = conn.execute("""
        SELECT status, priority, COUNT(*) n
        FROM incident_tracker
        WHERE status != 'CLOSED'
        GROUP BY status, priority
        ORDER BY status, priority
    """).fetchall()
    if rows:
        for r in rows:
            print(f"  {str(r['status']):25s} {str(r['priority'] or chr(8212)):15s} : {r['n']}")
    else:
        print("  No open incidents.")

    if not args.dry_run:
        save_db(conn)
        print("\n[OK] Database saved.")
    else:
        conn.close()
        print("\n[DRY RUN] -- no changes written.")

    # Exit AFTER the commit: what was ingested is kept, and the run still says
    # whether monitoring was blind. 2 = degraded (see core/run_health.py).
    HEALTH.print_summary()
    return HEALTH.exit_code()

if __name__ == "__main__":
    sys.exit(main())
