#!/usr/bin/env python3
"""
Step 3 -- Monthly PPA Invoicing Pipeline
====================================================
Download PPA invoice emails from Gmail, analyse each invoice PDF for billing
issues, compose one outbound email per LLC with the invoice attached, save
them as Gmail drafts, then send a summary notification email.

What this script does:
  1. Authenticates with Gmail via OAuth2 (reuses token-invoicing.json)
  2. Searches Gmail for the 8 PPA invoice emails for the target month
  3. Downloads each invoice attachment → downloads/invoices/YYYY-MM/
  4. Reads site-to-llc.json (invoice_to_llc) and llc-email-config.json
  5. Analyses each PDF for common PPA billing issues (see analyse_invoice_pdf)
  6. Composes one email per LLC with the invoice PDF attached
  7. Saves each as a Gmail DRAFT (does NOT auto-send — review before sending)
  8. Sends a summary notification (with any billing flags) to the configured notification address

Usage:
    python 3_download_and_send_invoices.py                  # targets previous month
    python 3_download_and_send_invoices.py --month 2026-03  # specific month
  
Setup:
    pip install google-auth google-auth-oauthlib google-auth-httplib2 \
                google-api-python-client python-dateutil pdfplumber
    credentials.json must exist in this scripts/ folder (see GCP_OAUTH2_SETUP.md)

Notifications:
    A summary email is sent to the configured notification address after each run.
"""

import argparse
import json
import structlog
import mimetypes
import re
import sys
from datetime import date, datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from pathlib import Path

from typing import NamedTuple

from dateutil.relativedelta import relativedelta

# Ensure repo root is on sys.path before any core imports
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.providers.mail import get_mail_provider
from core.providers.mail.base import MailAttachment
from core.outbound_mail import outbound_settings, sign as outbound_sign
from core.ppa_uptime_flags import read_uptime_billing_issues, read_uptime_coverage
from core.run_health import RunHealth

# ─── Paths ────────────────────────────────────────────────────────────────────

SCRIPTS_DIR       = Path(__file__).parent
PROJECT_DIR       = SCRIPTS_DIR.parent
# Mail auth belongs to get_mail_provider(purpose="invoicing") — no credential
# constants here (W9.4).
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
SITE_TO_LLC_JSON = module_config_path("ppa-invoicing", "site-to-llc.json")
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
EMAIL_CONFIG_JSON = module_config_path("ppa-invoicing", "llc-email-config.json")

# -- Company config -----------------------------------------------------------
from core.config_loader import get_config
from db.connection import get_connection as _get_db_conn
_company     = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))
GMAIL_ACCOUNT = _company.get("gmail", {}).get("from_email", _company.get("admin_email", ""))

# ─── Logging ──────────────────────────────────────────────────────────────────

log = structlog.get_logger(__name__)

# ─── Config loading ───────────────────────────────────────────────────────────

def load_config() -> tuple[dict, dict]:
    """Load and validate both JSON config files."""
    for path in [SITE_TO_LLC_JSON, EMAIL_CONFIG_JSON]:
        if not path.exists():
            log.error(f"Config file not found: {path}")
            sys.exit(1)

    site_cfg  = json.loads(SITE_TO_LLC_JSON.read_text(encoding="utf-8"))
    email_cfg = json.loads(EMAIL_CONFIG_JSON.read_text(encoding="utf-8"))

    invoice_map = site_cfg.get("invoice_to_llc", {})
    if not invoice_map:
        log.error("invoice_to_llc section missing or empty in site-to-llc.json")
        sys.exit(1)

    llc_configs = email_cfg.get("llcs", {})
    if not llc_configs:
        log.error("llcs section missing or empty in llc-email-config.json")
        sys.exit(1)

    for llc, cfg in llc_configs.items():
        for addr in cfg.get("to", []) + cfg.get("cc", []):
            if "TODO" in addr:
                log.warning(f"  [{llc}] contains TODO placeholder: {addr}")

    log.info(f"Loaded {len(invoice_map)} invoice→LLC mappings")
    log.info(f"Loaded {len(llc_configs)} LLC email configs")
    return site_cfg, email_cfg

# ─── Email search & download ──────────────────────────────────────────────────

def search_invoice_emails(client, invoice_map: dict, target_month: date,
                          email_cfg: dict, llc_configs: dict) -> dict:
    """
    Search Gmail for each invoice subject prefix.
    Returns {project_co: message_metadata} for found emails.
    Invoices for month M arrive around the 1st of M+1.

    Sender filter (invoice_sender) is read from llc-email-config.json:
      - Global default : top-level "invoice_sender" key
      - Per-LLC override: "invoice_sender" inside the LLC's config block
    Set to "" to disable the sender filter for a specific LLC.
    """
    delivery_date   = target_month.replace(day=1) + relativedelta(months=1)
    after           = (delivery_date - relativedelta(days=3)).strftime("%Y/%m/%d")
    before          = (delivery_date + relativedelta(days=5)).strftime("%Y/%m/%d")
    global_sender   = email_cfg.get("invoice_sender", "").strip()
    # The source is chosen by the PERIOD the email states, not by sender. Our
    # own outbound invoice ("<LLC> PPA Invoice - August 2026") shares the
    # subject prefix and carries last month's PDF — on 2026-10-02 it was picked
    # for four September drafts. Excluding our domain is not the answer: the
    # Stem source invoices arrive via the Operations Google Group, which
    # rewrites the sender onto our own domain, so that filter dropped the real
    # invoices too (measured the same day).

    found = {}
    for subject_prefix, project_co in invoice_map.items():
        # Resolve sender: per-LLC override takes precedence over global
        llc_cfg        = llc_configs.get(project_co, {})
        sender         = llc_cfg.get("invoice_sender", global_sender).strip()
        # W11.4: subject:/from: stay in the portable query subset; the Gmail-only
        # has:attachment and after:/before: become structured params each backend
        # compiles natively (Graph hasAttachments eq true / receivedDateTime range).
        subject_q = " ".join(filter(None, [
            f'subject:"{subject_prefix}"',
            f'from:"{sender}"' if sender else "",
        ]))

        log.info(f"  Searching: {subject_prefix!r}")
        log.info(f"    Subject/from: {subject_q!r} | has_attachments=True | {after}..{before}")
        try:
            page = client.fetch_messages(
                query=subject_q, max_results=5,
                has_attachments=True, after=after, before=before,
            )
            messages = page.messages
        except Exception as e:
            log.error(f"  Email API error: {e}")
            continue
        chosen = pick_source_message(messages, target_month)
        if chosen is not None:
            found[project_co] = chosen
            log.info(f"    ✓ Found → {project_co}: {getattr(chosen, 'subject', '')!r}")
        else:
            log.warning(f"    ✗ Not found in tight window — {project_co}")
            # Fallback: wider window for late deliveries, plus the last days of
            # the month for early ones. It must NOT start at the 1st of the
            # target month — that is exactly when the PREVIOUS month's invoice
            # arrives, which is what this fallback picked up on 2026-10-02.
            fallback_after  = (delivery_date - relativedelta(days=5)).strftime("%Y/%m/%d")
            fallback_before = (delivery_date + relativedelta(days=15)).strftime("%Y/%m/%d")
            log.info(f"    Retrying with wider window: {fallback_after}..{fallback_before}")
            try:
                fallback_page = client.fetch_messages(
                    query=subject_q, max_results=5,
                    has_attachments=True, after=fallback_after, before=fallback_before,
                )
                chosen = pick_source_message(fallback_page.messages, target_month)
                if chosen is not None:
                    found[project_co] = chosen
                    log.info(f"    ✓ Found via fallback → {project_co}")
                else:
                    log.warning(
                        f"    ✗ Still not found — {project_co}\n"
                        f"      Subject/from : {subject_q!r}\n"
                        f"      Window       : {fallback_after}..{fallback_before}\n"
                        f"      If the email exists, check the exact subject line and update "
                        f"invoice_to_llc in site-to-llc.json."
                    )
                    if sender:
                        log.warning(
                            "      Tip: if this LLC uses a different sender, add "
                            '"invoice_sender" to its block in llc-email-config.json'
                        )
            except Exception as e:
                log.error(f"    Fallback search failed: {e}")

    return found

_SUBJ_RANGE_RE = re.compile(
    r"(\d{1,2})/\d{1,2}/(\d{4})\s*to\s*(\d{1,2})/\d{1,2}/(\d{4})")
_OUR_SUBJECT_RE = re.compile(
    r"-\s*(January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+\d{4}\s*$", re.IGNORECASE)


def subject_period_ok(subject: str, target_month: date) -> bool | None:
    """True/False when the subject states a period; None when it states none.

    Source invoices read '<name> - 9/1/2026 to 9/30/2026'. Our own outbound
    invoices read '<name> - September 2026' and are never a source: False.
    """
    subject = subject or ""
    m = _SUBJ_RANGE_RE.search(subject)
    if m:
        want = (target_month.month, target_month.year)
        return ((int(m.group(1)), int(m.group(2))) == want
                and (int(m.group(3)), int(m.group(4))) == want)
    if _OUR_SUBJECT_RE.search(subject):
        return False
    return None


def pick_source_message(messages, target_month: date):
    """Newest message whose subject states the target period; else the newest
    that states no period at all; never one stating another period or one of
    our own outbound invoices. None when nothing qualifies — the LLC is then
    reported missing instead of drafted with the wrong invoice."""
    unknown = None
    for msg in messages or []:
        verdict = subject_period_ok(getattr(msg, "subject", ""), target_month)
        if verdict is True:
            return msg
        if verdict is None and unknown is None:
            unknown = msg
    return unknown


def message_id_of(stub) -> str:
    """MailProvider list stubs carry `message_id`; accept legacy `id`/`thread_id` too."""
    if isinstance(stub, dict):
        return str(stub.get("message_id") or stub.get("id") or stub.get("thread_id", ""))
    return str(getattr(stub, "message_id", "") or "")

def save_attachment(att, dest_dir: Path) -> Path:
    """Write one MailAttachment to disk."""
    out_path = dest_dir / att.filename
    out_path.write_bytes(att.content)
    log.info(f"    Saved {len(att.content):,} bytes → {out_path.name}")
    return out_path

def download_all_invoices(client, found_emails: dict, target_month: date) -> dict:
    """Download attachments for all found invoice emails. Returns {project_co: [Path]}.

    W11 review fix: this used to fetch the message and walk
    ``MailMessage.raw["payload"]`` for attachment ids — Gmail's payload tree,
    which Graph has no equivalent for. So the W11 work made the *search*
    portable and left the very next step Gmail-only: on Outlook the script
    found the invoice mail and then reported "No attachments found" and
    skipped the LLC. ``fetch_attachments`` is the protocol's portable
    equivalent and returns the bytes directly, which is also one round trip
    fewer than get_message + per-attachment download.
    """
    month_str = target_month.strftime("%Y-%m")
    dest_dir  = PROJECT_DIR / "downloads" / "invoices" / month_str
    dest_dir.mkdir(parents=True, exist_ok=True)

    downloads = {}
    for project_co, msg_stub in found_emails.items():
        log.info(f"Downloading invoice for: {project_co}")
        try:
            msg_id = message_id_of(msg_stub)
            attachments = client.fetch_attachments(msg_id)
            if not attachments:
                log.warning(f"  No attachments found for {project_co}")
                continue
            downloads[project_co] = [
                save_attachment(att, dest_dir) for att in attachments
            ]
        except Exception as e:
            log.error(f"  Failed to download invoice for {project_co}: {e}")

    return downloads

# ─── PDF Invoice Analysis ─────────────────────────────────────────────────────
#
# All PPA invoices share one consistent template:
#
#  Page 1 — summary:
#    Header: Terms | TotalAmountDue | TotalEnergyDelivered(kWh) | DueDate | StartDate | EndDate
#    Data  : Net15   $XX,XXX.XX        XXXXXX.XX                  ...       March1,2026  March31,2026
#    Line items table: Item# | Site | Energy Delivered (kWh) | Amount ($)
#    Totals row: Total | [sum_kWh] | [sum_$]
#
#  Page 2+ — one page per site:
#    Effective rate:      $ 0.XXXXXX   ← PPA rate (user-confirmed field name)
#    Difference (usage):  XXXXXX kWh   ← kWh consumed (user-confirmed)
#    Total amount due:    $ XX,XXX.XX  ← per-site billed amount (user-confirmed)
#    (Vertical sidebar text A/M/O/U/N/T etc. is interspersed but labels survive intact)
#
# For multi-site invoices we collect ALL per-site values, sum them, and
# cross-check against the Page 1 totals.

ISSUE_LABELS = {
    "NEGATIVE_ENERGY"  : "⛔ NEGATIVE Difference (usage) — meter or data error",
    "ZERO_ENERGY"      : "⚠  Zero kWh on one or more sites — possible outage or reporting failure",
    "LOW_ENERGY"       : "⚠  Energy < 100 kWh on a site — suspiciously low for a full month",
    "MATH_MISMATCH"    : "⚠  Per-site math error: Effective rate × Difference(usage) ≠ Total amount due (>2%)",
    "TOTAL_MISMATCH"   : "⚠  Sum of site totals does not match Page 1 invoice total (>1%)",
    "RATE_INCONSISTENT": "⚠  PPA rate varies across sites in the same invoice — expected uniform rate",
    "WRONG_PERIOD"     : "⚠  Billing period on invoice does not match target month",
    "MISSING_FIELDS"   : "⚠  Could not parse one or more key fields from the PDF",
    "PARSE_FAILED"     : "✗  PDF text extraction failed — manual review required",
}

def _grab(text: str, pattern: str, flags: int = re.IGNORECASE) -> float | None:
    """Return first captured group as float (strips $, commas). None if not found."""
    m = re.search(pattern, text, flags)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "").replace("$", "").strip())
    except (ValueError, AttributeError):
        return None

def _grab_all(text: str, pattern: str, flags: int = re.IGNORECASE) -> list[float]:
    """Return all non-None matches as a list of floats."""
    results = []
    for m in re.finditer(pattern, text, flags):
        try:
            results.append(float(m.group(1).replace(",", "").replace("$", "").strip()))
        except (ValueError, AttributeError):
            pass
    return results

def _parse_page1(page_text: str) -> dict:
    """
    Parse the Page 1 summary.
    Extracts TotalAmountDue, TotalEnergyDelivered, StartDate, EndDate.
    The summary data row looks like:
      Net15 $24,310.55 175260.40 April15,2026 March1,2026 March31,2026
    """
    out = {
        "p1_total_due"  : None,
        "p1_total_kwh"  : None,
        "p1_start_date" : None,
        "p1_end_date"   : None,
    }

    # Summary data row — Net<n> $amount kwh date date date
    m = re.search(
        r"Net\d+\s+\$([\d,]+\.\d{2})\s+([\d,]+\.?\d*)\s+\S+\s+(\S+)\s+(\S+)",
        page_text, re.IGNORECASE
    )
    if m:
        out["p1_total_due"] = float(m.group(1).replace(",", ""))
        out["p1_total_kwh"] = float(m.group(2).replace(",", ""))
        out["p1_start_date"] = m.group(3)
        out["p1_end_date"]   = m.group(4)

    return out

def _parse_site_page(page_text: str) -> dict | None:
    """
    Parse a single site detail page (Page 2+).

    All site pages contain "Difference (usage):" and "Total amount due:".
    The "Effective rate:" line is only rendered when the AMOUNTS sidebar aligns
    correctly; on other pages "Cost per kWh:" carries the same value and is
    always present.  We fall back through all three rate sources.

    Returns None if the page does not look like a site detail page.
    """
    # ── Presence check: both anchor fields must exist ─────────────────────────
    has_diff  = bool(re.search(r"Difference\s*\(usage\):", page_text, re.IGNORECASE))
    has_total = bool(re.search(r"Total amount due:", page_text, re.IGNORECASE))
    if not (has_diff or has_total):
        return None   # not a site page

    # ── PPA rate (try all three field names in order of preference) ───────────
    rate = (
        _grab(page_text, r"Effective rate:\s*\$?\s*([\d]+\.[\d]+)")
        or _grab(page_text, r"Cost per kWh:\s*\$?\s*([\d]+\.[\d]+)")
        or _grab(page_text, r"Rate schedule:[^\$]*\$\s*([\d]+\.[\d]+)")
    )

    # ── kWh consumed — "Difference (usage): 101450 kWh" ──────────────────────
    # May have trailing "A" from vertical sidebar; captured group ends before kWh
    kwh = _grab(page_text, r"Difference\s*\(usage\):\s*([\-]?[\d,]+\.?\d*)\s*kWh")

    # ── Per-site billed amount — "Total amount due: $ 15120.40" ──────────────
    total = _grab(page_text, r"Total amount due:\s*\$?\s*([\d,]+\.\d{2})")

    return {
        "effective_rate"  : rate,
        "diff_usage_kwh"  : kwh,
        "site_total_due"  : total,
    }

_MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"], start=1)}
_PERIOD_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-\d{2}-(\d{4})-(\d{2})-\d{2}_")


def _year_month(text: str) -> tuple[int, int] | None:
    """(year, month) from 'March1,2026', 'March 1, 2026', '9/1/2026' or '2026-09-01'."""
    t = (text or "").strip()
    m = re.search(r"([A-Za-z]+)\s*\d{1,2}\s*,?\s*(\d{4})", t)
    if m and m.group(1).lower() in _MONTHS:
        return int(m.group(2)), _MONTHS[m.group(1).lower()]
    m = re.search(r"\b(\d{1,2})/\d{1,2}/(\d{4})\b", t)
    if m:
        return int(m.group(2)), int(m.group(1))
    m = re.search(r"\b(\d{4})-(\d{2})-\d{2}\b", t)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def _billing_period_ok(p1: dict, target_month: date) -> tuple[bool, str]:
    """
    Check Page 1 start/end dates fall in the target month AND year.
    Returns (ok, period_string).

    The old check accepted a date containing the month name, the month number
    OR THE YEAR — so any 2026 date passed for any 2026 month, and an August
    invoice sailed through as September (2026-10-02). A date that cannot be
    parsed still does not flag (can't judge), but one that parses must match.
    """
    start = p1.get("p1_start_date") or ""
    end   = p1.get("p1_end_date")   or ""
    if not start and not end:
        return True, "not found"   # can't judge — don't false-flag

    period_str = f"{p1.get('p1_start_date','?')} → {p1.get('p1_end_date','?')}"
    want = (target_month.year, target_month.month)
    parsed = [ym for ym in (_year_month(start), _year_month(end)) if ym]
    return all(ym == want for ym in parsed), period_str


def filename_period_mismatch(filename: str, target_month: date) -> str | None:
    """Reason string if the invoice FILE names a different billing period.

    Source invoices are named '<YYYY-MM-01>-<YYYY-MM-DD>_<name>.pdf'; that is a
    second, parse-free witness of the period the PDF covers.
    """
    m = _PERIOD_PREFIX_RE.match(Path(filename).name)
    if not m:
        return None
    if (int(m.group(1)), int(m.group(2))) != (target_month.year, target_month.month):
        return (f"invoice file is for {m.group(1)}-{m.group(2)}, expected "
                f"{target_month.strftime('%Y-%m')} ({Path(filename).name})")
    return None


def analyse_invoice_pdf(pdf_path: Path, target_month: date) -> dict:
    """
    Parse a PPA invoice PDF and flag common billing issues.

    Extracts from Page 1:  TotalAmountDue, TotalEnergyDelivered, billing period
    Extracts from Page 2+: Effective rate, Difference (usage), Total amount due
                           (one set per site; sums cross-checked against Page 1)

    Returns:
        {
          "file"          : filename,
          "num_sites"     : int,
          "sites"         : [{effective_rate, diff_usage_kwh, site_total_due}, ...],
          "total_kwh"     : float,    ← sum of Difference(usage) across sites
          "rate_per_kwh"  : float,    ← Effective rate (all sites should share one rate)
          "total_due"     : float,    ← Page 1 TotalAmountDue
          "period_str"    : str,
          "issues"        : [code, ...],
          "issue_labels"  : [str, ...],
          "issue_details" : {code: detail_str, ...},
          "ok"            : bool,
        }
    """
    result: dict = {
        "file"         : pdf_path.name,
        "num_sites"    : 0,
        "sites"        : [],
        "total_kwh"    : None,
        "rate_per_kwh" : None,
        "total_due"    : None,
        "period_str"   : None,
        "issues"       : [],
        "issue_labels" : [],
        "issue_details": {},
        "ok"           : True,
    }

    # ── Load pdfplumber ───────────────────────────────────────────────────────
    try:
        import pdfplumber
    except ImportError:
        result["issues"] = ["PARSE_FAILED"]
        result["issue_labels"] = ["pdfplumber not installed — run: pip install pdfplumber"]
        result["ok"] = False
        return result

    # ── Extract text page by page ─────────────────────────────────────────────
    try:
        with pdfplumber.open(pdf_path) as pdf:
            page_texts = [page.extract_text() or "" for page in pdf.pages]
    except Exception as e:
        result["issues"] = ["PARSE_FAILED"]
        result["issue_labels"] = [f"{ISSUE_LABELS['PARSE_FAILED']} ({e})"]
        result["ok"] = False
        return result

    if not any(t.strip() for t in page_texts):
        result["issues"] = ["PARSE_FAILED"]
        result["issue_labels"] = [ISSUE_LABELS["PARSE_FAILED"] + " (no text extracted — may be scanned image)"]
        result["ok"] = False
        return result

    # ── Page 1: invoice-level totals and billing period ───────────────────────
    p1 = _parse_page1(page_texts[0])
    result["total_due"] = p1["p1_total_due"]

    period_ok, period_str = _billing_period_ok(p1, target_month)
    result["period_str"] = period_str

    # ── Pages 2+: per-site Effective rate / Difference(usage) / Total due ─────
    sites = []
    for page_text in page_texts[1:]:
        site = _parse_site_page(page_text)
        if site:
            sites.append(site)

    result["sites"]     = sites
    result["num_sites"] = len(sites)

    # Aggregate across sites
    all_rates  = [s["effective_rate"]  for s in sites if s["effective_rate"]  is not None]
    all_kwh    = [s["diff_usage_kwh"]  for s in sites if s["diff_usage_kwh"]  is not None]
    all_totals = [s["site_total_due"]  for s in sites if s["site_total_due"]  is not None]

    if all_kwh:
        result["total_kwh"] = sum(all_kwh)
    if all_rates:
        # Use the most common rate; flag if they differ
        result["rate_per_kwh"] = round(sum(all_rates) / len(all_rates), 6)

    # ── Billing issues ────────────────────────────────────────────────────────
    issues  = []
    details = {}

    # 1. Negative kWh on any site
    neg_sites = [(i+1, s["diff_usage_kwh"]) for i, s in enumerate(sites)
                 if s.get("diff_usage_kwh") is not None and s["diff_usage_kwh"] < 0]
    if neg_sites:
        issues.append("NEGATIVE_ENERGY")
        details["NEGATIVE_ENERGY"] = ", ".join(
            f"site {i}: {kwh:,.1f} kWh" for i, kwh in neg_sites
        )

    # 2. Zero kWh on any site
    zero_sites = [(i+1, s["diff_usage_kwh"]) for i, s in enumerate(sites)
                  if s.get("diff_usage_kwh") is not None and s["diff_usage_kwh"] == 0]
    if zero_sites:
        issues.append("ZERO_ENERGY")
        details["ZERO_ENERGY"] = f"{len(zero_sites)} site(s) show 0 kWh"

    # 3. Suspiciously low kWh on any site (not zero/negative)
    low_sites = [(i+1, s["diff_usage_kwh"]) for i, s in enumerate(sites)
                 if s.get("diff_usage_kwh") is not None and 0 < s["diff_usage_kwh"] < 100]
    if low_sites:
        issues.append("LOW_ENERGY")
        details["LOW_ENERGY"] = ", ".join(
            f"site {i}: {kwh:,.1f} kWh" for i, kwh in low_sites
        )

    # 4. Per-site math: Effective rate × Difference(usage) ≈ site Total due (>2%)
    math_flags = []
    for i, s in enumerate(sites):
        r, k, t = s.get("effective_rate"), s.get("diff_usage_kwh"), s.get("site_total_due")
        if r and k and t and k > 0:
            computed  = r * k
            pct_diff  = abs(computed - t) / max(t, 0.01)
            if pct_diff > 0.02:
                math_flags.append(
                    f"site {i+1}: {k:,.1f} kWh × ${r:.6f} = ${computed:,.2f} "
                    f"vs invoiced ${t:,.2f} ({pct_diff*100:.1f}%)"
                )
    if math_flags:
        issues.append("MATH_MISMATCH")
        details["MATH_MISMATCH"] = "; ".join(math_flags)

    # 5. Sum of site totals vs Page 1 TotalAmountDue (>1%)
    if all_totals and result["total_due"]:
        site_sum = sum(all_totals)
        pct_diff = abs(site_sum - result["total_due"]) / max(result["total_due"], 0.01)
        if pct_diff > 0.01:
            issues.append("TOTAL_MISMATCH")
            details["TOTAL_MISMATCH"] = (
                f"sum of site totals ${site_sum:,.2f} ≠ "
                f"Page 1 total ${result['total_due']:,.2f} ({pct_diff*100:.1f}%)"
            )

    # 6. Inconsistent rate across sites
    if len(set(round(r, 5) for r in all_rates)) > 1:
        issues.append("RATE_INCONSISTENT")
        details["RATE_INCONSISTENT"] = (
            f"rates found: {sorted(set(round(r,5) for r in all_rates))}"
        )

    # 7. Billing period mismatch
    if not period_ok:
        issues.append("WRONG_PERIOD")
        details["WRONG_PERIOD"] = f"invoice period: {period_str}, expected {target_month.strftime('%B %Y')}"

    # 8. Could not parse key fields
    missing = []
    if result["total_kwh"]    is None: missing.append("kWh (Difference usage)")
    if result["rate_per_kwh"] is None: missing.append("Effective rate")
    if result["total_due"]    is None: missing.append("Total amount due")
    if missing:
        issues.append("MISSING_FIELDS")
        details["MISSING_FIELDS"] = f"could not parse: {', '.join(missing)}"

    result["issues"]       = issues
    result["issue_labels"] = [ISSUE_LABELS.get(c, c) for c in issues]
    result["issue_details"] = details
    result["ok"]           = len(issues) == 0
    return result

def analyse_all_invoices(downloads: dict, target_month: date) -> dict:
    """
    Run analyse_invoice_pdf on the primary PDF for each LLC.
    Returns {project_co: analysis_result}.
    """
    analyses = {}
    log.info("\nAnalysing invoice PDFs for billing issues...")

    for project_co, paths in downloads.items():
        pdf_paths = [p for p in paths if p.suffix.lower() == ".pdf"]
        target    = pdf_paths[0] if pdf_paths else paths[0]

        if target.suffix.lower() != ".pdf":
            log.info(f"  {project_co}: skipping (not a PDF: {target.name})")
            analyses[project_co] = {
                "file": target.name, "ok": True,
                "num_sites": 0, "sites": [],
                "issues": [], "issue_labels": [], "issue_details": {},
                "total_kwh": None, "rate_per_kwh": None,
                "total_due": None, "period_str": None,
            }
            continue

        r = analyse_invoice_pdf(target, target_month)

        if r["ok"]:
            kwh   = f"{r['total_kwh']:>12,.1f} kWh"  if r["total_kwh"]    is not None else "             —"
            rate  = f"${r['rate_per_kwh']:.6f}/kWh"  if r["rate_per_kwh"] is not None else "—"
            total = f"${r['total_due']:>10,.2f}"      if r["total_due"]    is not None else "—"
            sites = f"({r['num_sites']} site{'s' if r['num_sites']!=1 else ''})"
            log.info(f"  ✓ {project_co} {sites}: {kwh} @ {rate} = {total}")
        else:
            log.warning(f"  ⚠ {project_co}: {len(r['issues'])} issue(s) flagged")
            for code in r["issues"]:
                label  = ISSUE_LABELS.get(code, code)
                detail = r["issue_details"].get(code, "")
                log.warning(f"      {label}" + (f"\n        Detail: {detail}" if detail else ""))

        analyses[project_co] = r

    return analyses

# ─── Email composition ────────────────────────────────────────────────────────

def compose_email(
    project_co: str,
    llc_cfg: dict,
    email_cfg: dict,
    attachment_paths: list[Path],
    target_month: date,
    analysis: dict | None = None,
) -> MIMEMultipart:
    """Build a MIME email with the invoice attached."""
    month_str = target_month.strftime("%B")
    year_str  = target_month.strftime("%Y")

    outbound = outbound_settings()
    sender_email = outbound.from_email or email_cfg.get("from_email", GMAIL_ACCOUNT)
    signature = outbound.signature or "\n".join(
        x for x in (email_cfg.get("sender_name", ""),
                    email_cfg.get("company_name", COMPANY_NAME),
                    email_cfg.get("sender_email") or sender_email) if x)

    subject = llc_cfg["subject_template"].format(month=month_str, year=year_str)
    body    = email_cfg["body_template"].format(
        contact_name     = llc_cfg["contact_name"],
        month            = month_str,
        year             = year_str,
        project_co         = project_co,
        invoice_filename = ", ".join(p.name for p in attachment_paths),
        sender_name      = email_cfg.get("sender_name", ""),
        company_name     = email_cfg.get("company_name", COMPANY_NAME),
        sender_email     = email_cfg.get("sender_email") or sender_email,
        sender_phone     = email_cfg.get("sender_phone", ""),
        signature        = signature,
    )
    if "{signature}" not in email_cfg["body_template"]:
        # A template that predates {signature} still gets the outbound one.
        body = outbound_sign(body, outbound)

    msg = MIMEMultipart()
    msg["From"]    = outbound.from_header or email_cfg.get("from_email", GMAIL_ACCOUNT)
    msg["To"]      = ", ".join(llc_cfg["to"])
    msg["Cc"]      = ", ".join(llc_cfg.get("cc", []))
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    for path in attachment_paths:
        mime_type, _ = mimetypes.guess_type(str(path))
        if mime_type is None:
            mime_type = "application/octet-stream"
        main_type, sub_type = mime_type.split("/", 1)

        with open(path, "rb") as f:
            attachment = MIMEBase(main_type, sub_type)
            attachment.set_payload(f.read())

        encoders.encode_base64(attachment)
        attachment.add_header(
            "Content-Disposition", "attachment", filename=path.name
        )
        msg.attach(attachment)

    return msg

def load_month_drafts(month_str: str) -> dict:
    """Return {project_co: {draft_id, message_id, status}} for this month from DB."""
    try:
        conn = _get_db_conn("office_manager")
        cur  = conn.execute(
            "SELECT project_co, gmail_draft_id, gmail_message_id, status "
            "FROM invoice_drafts WHERE month = ?",
            (month_str,),
        )
        rows = {r["project_co"]: dict(r) for r in cur.fetchall()}
        conn.close()
        return rows
    except Exception as e:
        log.debug("Could not load invoice_drafts from DB: %s", e)
        return {}

def upsert_invoice_draft(month_str: str, project_co: str, *,
                         draft_id: str = None, message_id: str = None,
                         subject: str = None, filename: str = None,
                         billing_flags: list = None, status: str = "draft",
                         sent_at: str = None):
    """Insert or update one row in invoice_drafts."""
    import json as _json
    flags_json = _json.dumps(billing_flags) if billing_flags else None
    try:
        conn = _get_db_conn("office_manager")
        conn.execute(
            """INSERT INTO invoice_drafts
                   (month, project_co, gmail_draft_id, gmail_message_id,
                    subject, invoice_filename, billing_flags, status, sent_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (month, project_co) DO UPDATE SET
                   gmail_draft_id   = COALESCE(EXCLUDED.gmail_draft_id,   invoice_drafts.gmail_draft_id),
                   gmail_message_id = COALESCE(EXCLUDED.gmail_message_id, invoice_drafts.gmail_message_id),
                   subject          = COALESCE(EXCLUDED.subject,          invoice_drafts.subject),
                   invoice_filename = COALESCE(EXCLUDED.invoice_filename, invoice_drafts.invoice_filename),
                   billing_flags    = COALESCE(EXCLUDED.billing_flags,    invoice_drafts.billing_flags),
                   status           = EXCLUDED.status,
                   sent_at          = COALESCE(EXCLUDED.sent_at,          invoice_drafts.sent_at)""",
            (month_str, project_co, draft_id, message_id,
             subject, filename, flags_json, status, sent_at),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.debug("invoice_drafts upsert failed for %s: %s", project_co, e)

def render_subject(llc_cfg: dict, target_month: date) -> str:
    """The outbound subject for this LLC and month (what Gmail will show)."""
    return llc_cfg["subject_template"].format(
        month=target_month.strftime("%B"), year=target_month.strftime("%Y"))


class Disposition(NamedTuple):
    """Where this LLC's invoice for the month stands in the mailbox.

    state: ``draft``   a draft with this EXACT subject exists (ref = draft id)
           ``sent``    no draft, but a message with this EXACT subject is in
                       Sent (ref = message id) -- a human already sent it
           ``gone``    neither: nothing has been drafted or sent
           ``unknown`` the mailbox could not be asked; the caller must NOT
                       draft (a transient failure must not make a duplicate)
    """
    state: str
    ref: str | None = None
    reason: str | None = None     # why the state is ``unknown``


def _unread_subject(item) -> bool:
    """A hit whose subject came back empty. The provider can swallow a
    per-message hydration error and hand back a stub with ``subject=""``; that
    hit may well be OUR draft or sent copy, so it is not evidence of absence."""
    return not (getattr(item, "subject", None) or "").strip()


def _same_subject(a: str | None, b: str) -> bool:
    return (a or "").strip() == b.strip()


def draft_disposition(client, subject: str) -> Disposition:
    """Classify the invoice as draft | sent | gone (| unknown on a lookup error).

    Nothing used to write ``invoice_drafts.status='sent'``, so once the human
    sent a draft its row (and the Gmail draft) vanished, the DB said ``draft``,
    the "is the draft still there" probe said no, and the next run redrafted an
    invoice the customer already had -- while the status email itself told the
    operator to re-run. When the draft is gone we therefore look in Sent.

    Matching is by EXACT subject after the provider's search: the provider's
    ``subject:"..."`` is a phrase/token match, so a sibling LLC whose subject
    merely contains ours plus extra tokens is also returned, and ``drafts[0]``
    used to be taken on trust.
    """
    unread = []
    try:
        drafts = client.list_drafts(query=f'subject:"{subject}"', max_results=10)
        for d in drafts or []:
            if _same_subject(getattr(d, "subject", ""), subject):
                return Disposition("draft", getattr(d, "draft_id", None))
            if _unread_subject(d):
                unread.append("a draft")
    except Exception as e:
        log.warning(f"    Could not check existing drafts: {e}")
        return Disposition("unknown")
    try:
        page = client.fetch_messages(
            query=f'subject:"{subject}"', max_results=10, folder_scope="sent")
        for m in getattr(page, "messages", None) or []:
            if _same_subject(getattr(m, "subject", ""), subject):
                return Disposition("sent", message_id_of(m))
            if _unread_subject(m):
                unread.append("a sent message")
    except Exception as e:
        log.warning(f"    Could not check Sent mail: {e}")
        return Disposition("unknown")
    if unread:
        # No exact match, but a hit could not be read: "gone" here would create
        # a duplicate customer-facing draft on the strength of a blank.
        reason = (f"Gmail returned {' and '.join(sorted(set(unread)))} matching this "
                  f"invoice with an EMPTY subject (message could not be read) — "
                  f"cannot tell whether it is already drafted or sent; not drafting")
        log.warning(f"    {reason}")
        return Disposition("unknown", reason=reason)
    return Disposition("gone")


def invoice_health(invoice_map: dict, downloads: dict,
                   wrong_period: dict, not_drafted: dict) -> RunHealth:
    """Exit-code verdict: every LLC in the invoice map must end up drafted,
    already-sent or existing. A missing source invoice, a wrong-period refusal,
    or a config problem (no email entry, empty ``to``) is DEGRADED (exit 2) --
    it used to exit 0 and read as "Complete"."""
    health = RunHealth("ppa-step3")
    llcs = list(dict.fromkeys(invoice_map.values()))
    health.attempt(len(llcs))
    for llc in llcs:
        if llc in wrong_period:
            health.fail(f"{llc}: not drafted — {wrong_period[llc]}")
        elif llc in not_drafted:
            health.fail(f"{llc}: not drafted — {not_drafted[llc]}")
        elif llc not in downloads:
            health.fail(f"{llc}: no source invoice found for the month")
    return health


def _mime_parts(mime_msg: MIMEMultipart) -> dict:
    """The provider kwargs (to, cc, subject, body, attachments, from_addr) of a
    message built by ``compose_email`` — one decoder for draft and send."""
    body_text   = ""
    attachments = []
    for part in mime_msg.walk():
        ct = part.get_content_type()
        fn = part.get_filename()
        if ct == "text/plain" and not fn:
            charset   = part.get_content_charset() or "utf-8"
            body_text = part.get_payload(decode=True).decode(charset, errors="replace")
        elif fn:
            data = part.get_payload(decode=True)
            if data:
                attachments.append({"data": data, "filename": fn})

    cc_raw = mime_msg.get("Cc", "")
    cc     = [a.strip() for a in cc_raw.split(",") if a.strip()] or None

    return dict(
        to=[a.strip() for a in (mime_msg["To"] or "").split(",") if a.strip()],
        subject=mime_msg["Subject"] or "",
        body=body_text,
        attachments=[
            MailAttachment(filename=a.get("filename", "attachment"),
                           content=a.get("data", b""))
            for a in (attachments or [])
        ] or None,
        cc=cc,
        # The From the message was composed with (outbound_email.from_email).
        # It used to be dropped here, so drafts came from the bare mailbox.
        from_addr=mime_msg["From"] or None,
    )


def create_gmail_draft(client, mime_msg: MIMEMultipart) -> str:
    return client.create_draft(**_mime_parts(mime_msg)).draft_id


def send_invoice_email(client, mime_msg: MIMEMultipart):
    """Send the invoice to the offtaker (outbound_email.delivery.ppa_invoice =
    "send"). Returns the provider's ``SentMail``. Re-running is safe: the next
    run's ``draft_disposition`` finds it in Sent by exact subject."""
    return client.send_external(**_mime_parts(mime_msg))


def send_hold_reason(project_co: str, analysis: dict | None,
                     uptime_issues, uptime_coverage) -> str | None:
    """Why this invoice must NOT go out unreviewed, or None when it may be sent.

    Automatic sending is only for an invoice nothing doubts. Each reason is a
    check that already existed and used to be read by the person reviewing the
    draft; under "send" nobody reads the draft, so the check keeps it one.
    ``uptime_issues`` / ``uptime_coverage`` come from ``core.ppa_uptime_flags``
    (``None`` = step 2's sidecar unreadable = unknown, never a pass).
    """
    if analysis and not analysis.get("ok", True):
        labels = ", ".join(analysis.get("issue_labels") or []) or "invoice PDF check"
        return f"invoice PDF flagged ({labels})"
    if uptime_issues is None or uptime_coverage is None:
        return "step 2 uptime results unreadable — billing-issue check unknown"
    if project_co not in uptime_coverage:
        return "no uptime data for this LLC — billing-issue check not run"
    for issue in uptime_issues:
        if issue.get("llc") == project_co:
            return (f"uptime billing issue at {issue.get('site')} "
                    f"(a day under 10% — check billing before invoicing)")
    return None

# ─── Summary notification ─────────────────────────────────────────────────────

def send_notification(
    service,
    email_cfg: dict,
    target_month: date,
    found_emails: dict,
    downloads: dict,
    analyses: dict,
    draft_ids: dict,
    missing_llcs: list[str],
    skipped_drafts: dict | None = None,
):
    """Send a plain-text summary email (including any billing flags)."""
    skipped_drafts = skipped_drafts or {}
    notify_to   = email_cfg.get("notification_email", _company.get("notification_email", GMAIL_ACCOUNT))
    month_label = target_month.strftime("%B %Y")
    month_str   = target_month.strftime("%Y-%m")

    flagged_llcs = {llc: r for llc, r in analyses.items() if not r.get("ok", True)}

    lines = [
        f"{COMPANY_NAME} -- Monthly PPA Invoice Pipeline Summary",
        f"Month    : {month_label}",
        f"Run time : {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "Mode     : DRAFTS CREATED (review before sending)",
        "",
        "─" * 56,
        f"INVOICE ANALYSIS SUMMARY ({len(analyses)} invoices reviewed):",
        "  Status  LLC                                  kWh          Total",
    ]

    for llc, r in analyses.items():
        status = "✓ OK  " if r.get("ok", True) else "⚠ FLAG"
        kwh    = f"{r['energy_kwh']:>12,.1f}" if r.get("energy_kwh") is not None else "          —"
        total  = f"${r['total_due']:>10,.2f}" if r.get("total_due") is not None else "           —"
        lines.append(f"  {status}  {llc:<38} {kwh}  {total}")

    if flagged_llcs:
        lines += ["", "─" * 56, f"⚠ BILLING FLAGS — ACTION REQUIRED ({len(flagged_llcs)} invoice(s)):"]
        for llc, r in flagged_llcs.items():
            lines.append(f"\n  {llc}  [{r['file']}]")
            for label in r.get("issue_labels", []):
                lines.append(f"    • {label}")
            if "math_detail" in r:
                lines.append(f"    • Detail: {r['math_detail']}")
            if "missing_fields" in r:
                lines.append(f"    • Could not parse: {', '.join(r['missing_fields'])}")
    else:
        lines += ["", "  ✓ All invoices passed billing checks."]

    lines += [
        "",
        "─" * 56,
        f"INVOICES DOWNLOADED ({len(downloads)}/{len(found_emails)} found):",
    ]
    for llc, paths in downloads.items():
        for p in paths:
            lines.append(f"  ✓ {llc}: {p.name}")

    if missing_llcs:
        lines += ["", f"⚠ NOT FOUND IN GMAIL ({len(missing_llcs)}):"]
        for llc in missing_llcs:
            lines.append(f"  ✗ {llc}")

    lines += ["", "─" * 56, f"DRAFTS CREATED ({len(draft_ids)}):"]
    for llc in draft_ids:
        lines.append(f"  [DRAFT] {llc}")

    if skipped_drafts:
        lines += [
            "",
            f"DRAFTS SKIPPED — already existed ({len(skipped_drafts)}):",
        ]
        for llc in skipped_drafts:
            lines.append(f"  [SKIPPED] {llc} — draft already in Gmail, not duplicated")

    lines += [
        "",
        "─" * 56,
        f"Downloads: downloads/invoices/{month_str}/",
        "",
    ]
    lines.append("ACTION REQUIRED: Review drafts in Gmail before sending.")
    if flagged_llcs:
        lines.append("ACTION REQUIRED: Investigate flagged invoices before releasing drafts.")

    body = "\n".join(lines)

    # Subject signals billing issues clearly
    flag_tag = f" ⚠ {len(flagged_llcs)} BILLING FLAG(S)" if flagged_llcs else " ✓ All Clear"
    subject  = internal_subject(
        f"PPA Invoicing — {month_label} — "
        f"{len(downloads)} invoices, {len(draft_ids)} drafts{flag_tag}"
    )

    # This notification is plain text by design (a fixed-width run summary), so
    # there is no html_body. The hand-built MIME that used to sit here was dead
    # after the W3.5 migration — everything but its From header, which the
    # provider now carries directly.
    try:
        service.send_message(
            to=notify_to,
            subject=subject,
            body=body,
            from_addr=email_cfg.get("from_email", GMAIL_ACCOUNT),
        )
        log.info(f"✓ Summary notification sent to {notify_to}")
    except Exception as e:
        log.error(f"Failed to send notification: {e}")

# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Download PPA invoices, analyse for billing issues, draft outbound emails"
    )
    parser.add_argument(
        "--month", type=lambda s: datetime.strptime(s, "%Y-%m").date(),
        default=None, metavar="YYYY-MM",
        help="Target invoice month (default: previous calendar month)",
    )
    parser.add_argument(
        "--dry-run", dest="dry_run", action="store_true",
        help="Run full pipeline but skip drafts, DB writes, file saves, and notifications",
    )
    parser.add_argument(
        "--debug-search", action="store_true",
        help="Print raw Gmail query + results for each LLC; do not download or draft",
    )
    args = parser.parse_args()

    target_month = args.month.replace(day=1) if args.month else (
        date.today().replace(day=1) - relativedelta(months=1)
    )

    dry_run = args.dry_run
    log.info(f"{'='*60}")
    log.info(f"{COMPANY_NAME} PPA Invoice Pipeline -- Step 3")
    log.info(f"Target month : {target_month.strftime('%B %Y')}")
    if dry_run:
        log.info("Mode         : DRY RUN — full analysis, no side effects")
    else:
        log.info("Mode         : Save as DRAFTS (human review required)")
    log.info(f"{'='*60}")

    site_cfg, email_cfg = load_config()
    invoice_map = site_cfg["invoice_to_llc"]
    llc_configs = email_cfg["llcs"]

    log.info("Authenticating with email provider...")
    client = get_mail_provider(purpose="invoicing")
    log.info("✓ Authenticated")

    if args.debug_search:
        log.info("=== DEBUG SEARCH MODE ===")
        for subject_prefix, project_co in invoice_map.items():
            # Structured, like the real search below — a debug mode that runs a
            # different (Gmail-only) query than production reports on something
            # production never does.
            query = f'subject:"{subject_prefix}"'
            log.info(f"[{project_co}] Query: {query} | has_attachments=True")
            msgs = client.fetch_messages(query=query, max_results=10,
                                         has_attachments=True).messages
            log.info(f"  Found {len(msgs)} messages")
            for m in msgs:
                full = client.get_message(message_id_of(m))
                log.info(f"  - Date: {full.date} | From: {full.from_}")
                log.info(f"    Subject: {full.subject}")
        return

    # ── A: Find invoice emails ───────────────────────────────────────────────
    log.info(f"\nSearching Gmail for {len(invoice_map)} PPA invoice emails...")
    found_emails = search_invoice_emails(client, invoice_map, target_month,
                                          email_cfg, llc_configs)
    missing_llcs = [llc for llc in invoice_map.values() if llc not in found_emails]

    log.info(f"\nFound:   {len(found_emails)}/{len(invoice_map)}")
    if missing_llcs:
        log.warning(f"Missing: {missing_llcs}")

    if not found_emails:
        log.error("No invoice emails found. Check subject prefixes in site-to-llc.json.")
        sys.exit(1)

    # ── B: Download attachments ──────────────────────────────────────────────
    log.info("\nDownloading invoice attachments...")
    downloads = download_all_invoices(client, found_emails, target_month)
    _month_str = target_month.strftime("%Y-%m")

    # ── C: Analyse invoice PDFs for billing issues ───────────────────────────
    analyses = analyse_all_invoices(downloads, target_month)

    # Write per-LLC analysis results so run-pipeline.py can include them in status email
    if not dry_run:
        if analyses:
            analysis_meta = {}
            for llc, r in analyses.items():
                analysis_meta[llc] = {
                    "total_due"    : r.get("total_due"),
                    "total_kwh"    : r.get("total_kwh"),
                    "rate_per_kwh" : r.get("rate_per_kwh"),
                    "num_sites"    : r.get("num_sites", 0),
                    "ok"           : r.get("ok", True),
                    "issues"       : r.get("issues", []),
                    "issue_details": r.get("issue_details", {}),
                }
            analysis_path = PROJECT_DIR / "downloads" / f"{_month_str}_invoice_analysis.json"
            analysis_path.write_text(json.dumps(analysis_meta, indent=2), encoding="utf-8")
            log.info(f"Saved analysis map → {analysis_path.name}")

    flagged = {llc: r for llc, r in analyses.items() if not r.get("ok", True)}
    if flagged:
        log.warning(f"\n{'='*60}")
        log.warning(f"  ⚠ BILLING FLAGS — {len(flagged)} invoice(s) need review:")
        for llc, r in flagged.items():
            log.warning(f"  {llc}:")
            for label in r["issue_labels"]:
                log.warning(f"    {label}")
        log.warning(f"{'='*60}")
    else:
        log.info("\n✓ All invoices passed billing checks")

    # ── D: Compose and draft one email per LLC ───────────────────────────────
    auto_send = outbound_settings().sends("ppa_invoice")
    log.info("\nComposing emails (%s)...",
             "SEND mode — clean invoices go out now; flagged ones are held as drafts"
             if auto_send else "draft mode — review before sending")
    # Read once: the hold rule needs step 2's uptime verdict for every LLC.
    _proc_dir = PROJECT_DIR / "processed"
    _uptime_issues = read_uptime_billing_issues(_proc_dir, target_month.strftime("%Y-%m"))
    _uptime_cover  = read_uptime_coverage(_proc_dir, target_month.strftime("%Y-%m"))
    sent_now       = {}   # {project_co: message_id} — sent by THIS run
    held           = {}   # {project_co: reason} — send mode, kept as a draft
    draft_ids      = {}
    skipped_drafts = {}   # {project_co: existing_draft_id}
    wrong_period   = {}   # {project_co: reason} — never drafted
    not_drafted    = {}   # {project_co: reason} — config / compose problems
    sent_already   = {}   # {project_co: message_id} — a human already sent it

    month_str    = target_month.strftime("%Y-%m")
    db_drafts    = load_month_drafts(month_str)   # {project_co: row} from DB

    # An LLC that has an invoice mapping but no email config was silently never
    # invoiced (the loop walked llc_configs only). Walk the union.
    all_llcs = list(dict.fromkeys([*invoice_map.values(), *llc_configs]))

    for project_co in all_llcs:
        llc_cfg = llc_configs.get(project_co)
        if llc_cfg is None:
            not_drafted[project_co] = "no entry in llc-email-config.json (no recipients)"
            log.error(f"  ⛔ NOT DRAFTED → {project_co}: {not_drafted[project_co]}")
            continue

        attachment_paths = downloads.get(project_co, [])
        if not attachment_paths:
            log.warning(f"  ⚠ Skipping {project_co} — no invoice downloaded")
            continue

        all_addrs = llc_cfg.get("to", []) + llc_cfg.get("cc", [])
        if any("TODO" in a for a in all_addrs):
            not_drafted[project_co] = "TODO placeholder address in llc-email-config.json"
            log.warning(f"  ⚠ Skipping {project_co} — fill in TODO addresses in llc-email-config.json")
            continue
        if not [a for a in llc_cfg.get("to", []) if str(a).strip()]:
            not_drafted[project_co] = "no 'to' recipient configured in llc-email-config.json"
            log.error(f"  ⛔ NOT DRAFTED → {project_co}: {not_drafted[project_co]}")
            continue

        # ── Never draft an invoice for the wrong billing period ──────────
        reason = filename_period_mismatch(attachment_paths[0], target_month)
        if not reason and "WRONG_PERIOD" in (analyses.get(project_co) or {}).get("issues", []):
            reason = (analyses[project_co].get("issue_details") or {}).get(
                "WRONG_PERIOD", "billing period on the invoice does not match")
        if reason:
            wrong_period[project_co] = reason
            log.error(f"  ⛔ NOT DRAFTED → {project_co}: {reason}")
            continue

        try:
            expected_subject = render_subject(llc_cfg, target_month)
            analysis         = analyses.get(project_co, {})
            flags            = analysis.get("issue_labels", []) if not analysis.get("ok", True) else []
            invoice_filename = Path(attachment_paths[0]).name

            # ── Where does this invoice stand? 'sent' is final. A DB 'draft'
            # row is only trusted while the Gmail draft exists; when it is gone
            # the human may simply have SENT it, so Sent mail is searched by
            # exact subject before anything is redrafted -- the redraft of an
            # already-sent invoice is a customer-facing duplicate.
            db_row = db_drafts.get(project_co) or {}
            if db_row.get("status") == "sent":
                disp = Disposition("sent", db_row.get("gmail_message_id"))
            else:
                disp = draft_disposition(client, expected_subject)

            if disp.state == "sent":
                sent_already[project_co] = disp.ref
                skipped_drafts[project_co] = disp.ref
                log.info(f"  ─ SENT → {project_co} (subject: '{expected_subject}') — skipped")
                if not dry_run and db_row.get("status") != "sent":
                    upsert_invoice_draft(
                        month_str, project_co, message_id=disp.ref,
                        subject=expected_subject, filename=invoice_filename,
                        billing_flags=flags, status="sent",
                        sent_at=datetime.now().isoformat(timespec="seconds"),
                    )
                continue
            if disp.state == "draft":
                skipped_drafts[project_co] = disp.ref
                log.info(f"  ─ DRAFT EXISTS (Gmail) → {project_co}  "
                         f"(subject: '{expected_subject}') — skipped")
                if not dry_run:
                    upsert_invoice_draft(
                        month_str, project_co, draft_id=disp.ref,
                        subject=expected_subject, filename=invoice_filename,
                        billing_flags=flags, status="draft",
                    )
                continue
            if disp.state == "unknown":
                not_drafted[project_co] = disp.reason or (
                    "could not check Gmail for an existing "
                    "draft or sent copy — not drafting")
                log.error(f"  ⛔ NOT DRAFTED → {project_co}: {not_drafted[project_co]}")
                continue

            if db_row.get("status") == "draft":
                log.info(f"  ↻ {project_co}: DB says draft, but it is gone from Gmail "
                         f"and not in Sent — redrafting")

            mime_msg = compose_email(
                project_co, llc_cfg, email_cfg, attachment_paths, target_month,
                analysis=analyses.get(project_co),
            )
            hold = (send_hold_reason(project_co, analyses.get(project_co),
                                     _uptime_issues, _uptime_cover)
                    if auto_send else None)
            if auto_send and hold:
                held[project_co] = hold
                log.warning(f"  ⏸ HELD AS DRAFT → {project_co}: {hold}")
            if dry_run:
                verb = "send" if auto_send and not hold else "create draft for"
                log.info(f"  [DRY RUN] Would {verb} {project_co} — subject: '{expected_subject}'")
                draft_ids[project_co] = "(dry-run)"
            elif auto_send and not hold:
                sent = send_invoice_email(client, mime_msg)
                sent_now[project_co] = sent.message_id
                log.info(f"  ✉ SENT → {project_co}")
                upsert_invoice_draft(
                    month_str, project_co, message_id=sent.message_id,
                    subject=expected_subject, filename=invoice_filename,
                    billing_flags=flags, status="sent",
                    sent_at=datetime.now().isoformat(timespec="seconds"),
                )
            else:
                # A human reviews and sends: draft mode, or held in send mode.
                draft_id = create_gmail_draft(client, mime_msg)
                draft_ids[project_co] = draft_id
                log.info(f"  ✓ DRAFT → {project_co}")
                upsert_invoice_draft(
                    month_str, project_co,
                    draft_id=draft_id, subject=expected_subject,
                    filename=invoice_filename, billing_flags=flags,
                    status="draft",
                )

        except Exception as e:
            not_drafted[project_co] = f"drafting failed: {e}"
            log.error(f"  ✗ Failed for {project_co}: {e}")

    # Step 4 archives what this map lists. A wrong-period invoice is refused
    # for drafting above and must not be archived under the target month's
    # name either (it was: the map was written before the period check).
    if not dry_run:
        downloads_meta = {llc: [str(p) for p in paths]
                          for llc, paths in downloads.items()
                          if llc not in wrong_period}
        meta_path = PROJECT_DIR / "downloads" / f"{_month_str}_invoice_downloads.json"
        meta_path.write_text(json.dumps(downloads_meta, indent=2), encoding="utf-8")
        log.info(f"Saved download map → {meta_path.name}")
    else:
        log.info("[DRY RUN] Skipping download map JSON save")

    # ── Per-LLC results for the status report ─────────────────────────────
    # run-pipeline.py used to parse these out of logs/<month>_pipeline.log,
    # which nothing writes, so the report's per-LLC status and billing flags
    # were always empty in the cloud and "Complete" could not see a missing LLC.
    if not dry_run:
        results = {}
        for _llc in all_llcs:
            if _llc in sent_now:
                results[_llc] = {"status": "SENT_NOW"}
            elif _llc in draft_ids:
                results[_llc] = {"status": "DRAFT"}
                if _llc in held:
                    results[_llc]["held"] = held[_llc]
            elif _llc in sent_already:
                results[_llc] = {"status": "SENT"}
            elif _llc in skipped_drafts:
                results[_llc] = {"status": "SKIPPED"}
            elif _llc in wrong_period:
                results[_llc] = {"status": "NOT_DRAFTED", "reason": wrong_period[_llc]}
            elif _llc in not_drafted:
                results[_llc] = {"status": "NOT_DRAFTED", "reason": not_drafted[_llc]}
            elif _llc in missing_llcs or _llc not in downloads:
                results[_llc] = {"status": "MISSING",
                                 "reason": "no source invoice email found for the month"}
            else:
                results[_llc] = {"status": "NOT_DRAFTED", "reason": "see step 3 output"}
            if _llc in flagged:
                results[_llc]["billing_flags"] = flagged[_llc].get("issue_labels", [])
        try:
            res_path = PROJECT_DIR / "downloads" / f"{month_str}_invoice_results.json"
            res_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
            log.info(f"Saved results → {res_path.name}")
        except Exception as e:
            log.warning(f"Could not write invoice results: {e}")

    # ── E: Notification handled by run-pipeline.py ───────────────────────────
    # Status email is sent by the pipeline runner; step 3 does not send one.

    # ── Console summary ───────────────────────────────────────────────────────
    print(f"\n{'='*60}")
    print(f"  Pipeline complete — {target_month.strftime('%B %Y')}")
    print(f"  Invoices downloaded : {len(downloads)}/{len(invoice_map)}")
    print(f"  Invoice PDF flags   : {len(flagged)} ({'⚠ review required' if flagged else '✓ none'})")
    # The PDF checks cannot see a site that was down. Step 2's uptime flag
    # (any day under 10%) is reported here so "none" above is not read as
    # "nothing to check before sending".
    from core.ppa_uptime_flags import detail_lines as _uptime_lines, summary_line
    _uptime = _uptime_issues            # read once, before the send/draft loop
    print(f"  Uptime billing issue: {summary_line(_uptime)}")
    for _line in _uptime_lines(_uptime):
        print(f"    ─ {_line}")
    if auto_send:
        print(f"  Invoices SENT       : {len(sent_now)}")
        if held:
            print(f"  ⏸ Held as drafts    : {len(held)} (review and send by hand)")
            for llc, why in held.items():
                print(f"    ─ {llc}: {why}")
    print(f"  Emails drafted      : {len(draft_ids)}")
    if skipped_drafts:
        print(f"  Drafts skipped      : {len(skipped_drafts)} (already existed)")
        for llc in skipped_drafts:
            print(f"    ─ {llc}")
    if missing_llcs:
        print(f"  ⚠ Missing invoices  : {', '.join(missing_llcs)}")
    if wrong_period:
        print(f"  ⛔ NOT DRAFTED — wrong billing period ({len(wrong_period)}):")
        for llc, why in wrong_period.items():
            print(f"    ─ {llc}: {why}")
    if sent_already:
        print(f"  Already sent        : {len(sent_already)} (recorded as sent, not redrafted)")
    if not_drafted:
        print(f"  ⛔ NOT DRAFTED ({len(not_drafted)}):")
        for llc, why in not_drafted.items():
            print(f"    ─ {llc}: {why}")
    health = invoice_health(invoice_map, downloads, wrong_period, not_drafted)
    if health.is_degraded and not dry_run:
        print(f"  INCOMPLETE: {health.failed} of {len(set(invoice_map.values()))} LLC invoice(s) were not drafted")
    if flagged:
        print(f"\n  ⚠ Flagged LLCs      : {', '.join(flagged.keys())}")
        print(f"     → Details in summary email sent to {email_cfg.get('notification_email')}")
    if draft_ids:
        print(f"\n  ACTION: Review {len(draft_ids)} draft(s) in Gmail, then Send All.")
    print(f"{'='*60}")
    health.print_summary()
    return health.exit_code()

from core.logging_config import configure_logging
from core.email_subject import internal_subject
configure_logging()

if __name__ == "__main__":
    sys.exit(main())
