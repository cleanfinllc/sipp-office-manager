"""
step1_fetch.py — Step 1 of the AP Checker pipeline.

Searches Gmail for the configured source label (gmail.source_label in ap-config.json),
downloads PDF attachments (extracts from ZIP when needed),
saves each to the configured inbox folder,
applies the completed sublabel (gmail.completed_label),
and inserts a row into the invoices table.

Usage:
    python scripts/step1_fetch.py [--dry-run] [--max N]

Options:
    --dry-run         Fetch email metadata but don't save files or modify labels
    --max N           Process at most N emails (default: from ap-config.json)
    --refetch-missing Re-download PDFs for error invoices where the file is missing from Drive
"""

import argparse
import base64
import io
import json
import structlog
import os
import re
import sys
import zipfile
from datetime import datetime, timezone

from _common import (
    ap_config_path, vendor_map_path as _vendor_map_path,
    safe_filename, extract_pdf_text as _extract_text,
    get_or_default_store, identify_vendor_for_intake,
    ACTIVE_STATUSES, sql_in, content_sha256, normalize_received_at,
)
from db_init import init_db, open_db, save_db

from core.db_items import per_item
from core.gemini_helper import call_gemini_json
from core.prompts import RenderedPrompt, render

logger = structlog.get_logger(__name__)

# ── Auth ──────────────────────────────────────────────────────────────────────


def get_gmail_provider(config: dict):
    """Build a GmailProvider from stored credentials (backlog W3.4)."""
    from core.providers.mail import get_mail_provider
    # purpose="ap" is the whole request: the factory resolves the AP mailbox
    # (tenant.json mail_mailboxes) and, on Gmail, the AP token that selects it.
    # The provider itself comes from tenant.json -> mail_provider (one backend
    # per deployment, backlog W9).
    return get_mail_provider(purpose="ap")

# ── Vendor guess from email metadata ─────────────────────────────────────────

_STRIP = re.compile(r"(invoice|inv|billing|bill|statement|noreply|no-reply|donotreply|\d+)", re.I)
_SAFE = re.compile(r"[^A-Za-z0-9 \-]")

def _clean_vendor_name(raw: str) -> str:
    """Turn a messy string into a safe folder name."""
    name = _STRIP.sub("", raw).strip()
    name = _SAFE.sub("", name).strip()
    name = re.sub(r"\s+", " ", name)
    return name[:60] or "Unknown"

def guess_vendor_from_email(sender: str, subject: str) -> str:
    """Best-effort vendor name from email From: and Subject: fields."""
    # Prefer domain (always the company) over display name (often a person's name)
    m = re.search(r"@([^>]+)", sender)
    if m:
        domain = m.group(1).split(".")[0]  # e.g. "heliodyne" from heliodyne.com
        name = _clean_vendor_name(domain)
        if len(name) > 3:
            return name.title()

    # Fall back to display name: "Vendor Name <addr@domain.com>"
    m = re.match(r'^"?([^"<@]+)"?\s*<', sender)
    if m:
        name = _clean_vendor_name(m.group(1))
        if len(name) > 3:
            return name

    # Fall back to date-stamped Unknown
    today = datetime.now().strftime("%Y-%m-%d")
    return f"Unknown_{today}"

# ── Gmail label helpers ───────────────────────────────────────────────────────

def get_or_create_label(provider, label_name: str) -> str:
    """Return label ID for label_name via MailProvider, creating it if absent."""
    for lbl in provider.list_labels():
        if lbl.get("name", "").lower() == label_name.lower():
            return lbl["id"]
    new_lbl = provider.create_label(label_name)
    logger.info("Created label: %s (id=%s)", label_name, new_lbl.get("id"))
    return new_lbl["id"]

# ── PDF/ZIP extraction ────────────────────────────────────────────────────────

def extract_pdfs_from_part(part: dict) -> list[tuple[str, bytes]]:
    """Extract (filename, pdf_bytes) from a Gmail message part.

    Handles:
    - Direct PDF attachments
    - ZIP attachments containing PDFs
    """
    results = []
    mime = part.get("mimeType", "")
    filename = part.get("filename", "")
    body_data = part.get("body", {}).get("data", "")

    if not body_data:
        return results

    raw = base64.urlsafe_b64decode(body_data + "==")

    if mime == "application/pdf" or filename.lower().endswith(".pdf"):
        fname = filename or "invoice.pdf"
        results.append((fname, raw))

    elif mime in ("application/zip", "application/x-zip-compressed") or filename.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                for member in zf.namelist():
                    if member.lower().endswith(".pdf"):
                        pdf_bytes = zf.read(member)
                        results.append((os.path.basename(member), pdf_bytes))
                        logger.info("Extracted %s from ZIP %s", member, filename)
        except zipfile.BadZipFile:
            logger.warning("Could not open ZIP: %s", filename)

    return results

#: An image below this size is a signature logo or a tracking pixel, not an
#: invoice someone photographed — it must not turn a body-only email into a
#: review row.
_TRIVIAL_IMAGE_BYTES = 30_000


def collect_attachments_detailed(provider, message_id: str):
    """(pdfs, others) for a message.

    ``pdfs`` is ``[(filename, bytes)]`` for PDF attachments and PDFs inside ZIPs.
    ``others`` is ``[(filename, content_type, bytes)]`` for attachments that are
    NOT a PDF (JPG scans, DOCX, XLSX, a ZIP with no PDF in it), minus trivial
    images. A provider error PROPAGATES: it used to be swallowed into an empty
    list, so one transient Gmail 500 made the message look attachment-less, it
    was recorded ``skipped``, labelled Completed, and never looked at again.
    """
    atts = provider.fetch_attachments(message_id)
    pdfs: list[tuple[str, bytes]] = []
    others: list[tuple[str, str, bytes]] = []
    for att in atts:
        raw = att.content or b""
        mime = (att.content_type or "").lower()
        fname = att.filename or "attachment"
        if mime == "application/pdf" or fname.lower().endswith(".pdf"):
            pdfs.append((fname, raw))
        elif "zip" in mime or fname.lower().endswith(".zip"):
            found = False
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    for member in zf.namelist():
                        if member.lower().endswith(".pdf"):
                            pdfs.append((os.path.basename(member), zf.read(member)))
                            found = True
                            logger.info("Extracted %s from ZIP %s", member, fname)
            except zipfile.BadZipFile:
                logger.warning("Could not open ZIP: %s", fname)
            if not found:
                others.append((fname, mime or "application/zip", raw))
        elif mime.startswith("image/") and len(raw) < _TRIVIAL_IMAGE_BYTES:
            continue
        else:
            others.append((fname, mime or "application/octet-stream", raw))
    return pdfs, others


def collect_attachments(provider, message_id: str) -> list[tuple[str, bytes]]:
    """PDF attachments (including those in ZIPs) of a message. Raises on a
    provider error — see :func:`collect_attachments_detailed`.

    Transport goes through the provider-neutral MailProvider interface
    (GmailProvider.fetch_attachments already decodes attachment bytes), so the
    same code works against any mail provider. ZIP extraction stays here as
    provider-agnostic business logic.
    """
    return collect_attachments_detailed(provider, message_id)[0]


def get_email_metadata(provider, message_id: str) -> dict:
    """Return {sender, subject, thread_id, received_at} for a message via MailProvider.

    Read from the NEUTRAL MailMessage fields, not ``raw``. This used to walk
    ``raw["payload"]["headers"]`` and ``raw["threadId"]`` — Gmail's payload
    tree. On Microsoft 365 ``raw`` is Graph's ``additional_data``, so every
    field here came back empty and each invoice was logged with no sender, no
    subject and no thread: AP intake ran on Outlook and recorded nothing
    identifying about what it had processed. It also keyed the headers with
    verbatim casing, the same case-sensitivity that broke Gmail's own sent
    mail (see CLAUDE.md, "Gmail was no better").
    """
    msg = provider.get_message(message_id)
    return {
        "sender": msg.from_ or "",
        "subject": msg.subject or "",
        "thread_id": msg.thread_id or "",
        # ISO-8601 UTC always: the column is TEXT and held RFC-2822 strings in
        # some rows, which broke a ::date cast. An unreadable date is None.
        "received_at": (normalize_received_at(msg.date) if msg.date
                        else datetime.now(timezone.utc).isoformat()),
    }

# ── File saving ───────────────────────────────────────────────────────────────

def save_invoice_to_inbox(store, inbox_root: str, vendor: str, filename: str, pdf_bytes: bytes,
                          dry_run: bool, subject: str = "", pdf_text: str = "",
                          folders: list | None = None,
                          resolve_folder: bool = True,
                          fallback_folder: str | None = None) -> str:
    """Save PDF bytes under an EXISTING vendor folder via the storage provider.

    The vendor folders are a curated, deduplicated set, so the extracted vendor
    name is matched to one of them (exact-normalized first, then Gemini) instead
    of being turned into a new folder — which is what produced duplicates like
    "Heliodyne" / "Heliodyne Inc". Anything unmatched lands in ``fallback_folder``
    (default _Review): a non-invoice document and an unmatched INVOICE no longer
    share one folder, so Inbox Triage can show "please ignore" separately from
    "please pay".

    ``resolve_folder=False`` when the caller has ALREADY chosen the destination.
    The _Review path did not, so every non-invoice document spent an LLM call
    asking which vendor folder best matches the literal string "_Review" — which
    is a sentinel, not a vendor. Gemini answered, correctly and uselessly, "not a
    recognizable company name" every time. In an instrumented 10-email run that
    was 18 of 22 Gemini calls (~86%) and 38s of a 118s wall clock, and it filled
    the log with lines that read like failures.

    Returns the provider-relative destination path.
    """
    from _common import match_vendor_folder

    if resolve_folder:
        match_kwargs = {"fallback": fallback_folder} if fallback_folder else {}
        folder, conf, reason = match_vendor_folder(
            store, inbox_root, vendor, subject=subject, pdf_text=pdf_text,
            folders=folders, **match_kwargs,
        )
        logger.info("[folder] '%s' → %s (%.2f) %s", vendor, folder, conf, reason)
    else:
        folder = vendor
    vendor_rel = f"{inbox_root}/{safe_filename(folder)}"
    dest_rel   = f"{vendor_rel}/{safe_filename(filename)}"

    if dry_run:
        logger.info("[DRY RUN] Would save: %s", dest_rel)
        return dest_rel

    store.makedirs(vendor_rel)

    # Avoid overwrite — append _2, _3, etc.
    base_rel = dest_rel[:-4] if dest_rel.lower().endswith(".pdf") else dest_rel
    ext = ".pdf" if dest_rel.lower().endswith(".pdf") else ""
    counter = 2
    while store.exists(dest_rel):
        dest_rel = f"{base_rel}_{counter}{ext}"
        counter += 1

    store.write_bytes(dest_rel, pdf_bytes)
    logger.info("Saved: %s (%d bytes)", dest_rel, len(pdf_bytes))
    return dest_rel

# ── PDF classification ────────────────────────────────────────────────────────
#
# Each PDF attachment is independently classified as 'invoice' or 'review'
# before being saved.  Report PDFs (field visits, site inspections, panel
# washing reports, etc.) go to Inbox/_Review/ and never enter the AP pipeline.
#
# Scoring logic:
#   Strong invoice signals  — any one match → 'invoice'
#   Moderate invoice signals — 2+ hits, OR 1 hit + at least one $ amount → 'invoice'
#   Report signals          — any match AND no invoice signals → 'review'
#   No extractable text     — 'review'  (scanned image; admin decides)
#   Ambiguous               — 'review'  (safer than silently misfiling a report)

# Patterns searched in lowercased text (first 2 pages, max 3000 chars)
_STRONG_INVOICE = [
    r"amount\s+due",
    r"total\s+due",
    r"balance\s+due",
    r"payment\s+due",
    r"invoice\s*#",
    r"invoice\s+no\.?",
    r"inv\.?\s*#",
    r"inv\.?\s*no\.?",
    r"bill\s+to\b",
    r"billed\s+to\b",
    r"please\s+remit",
    r"remit\s+to\b",
    r"net\s*\d+\s*days",
    r"net\s*30",
    r"net\s*15",
    r"net\s*60",
    r"payment\s+terms",
]

_MODERATE_INVOICE = [
    r"\binvoice\b",
    r"\bsubtotal\b",
    r"due\s+date",
    r"\bremittance\b",
    r"purchase\s+order",
    r"\bpo\s*#",
    r"tax\s+amount",
    r"grand\s+total",
]

# Matches dollar amounts like $1,234.56 or $500
_DOLLAR_RE = re.compile(r"\$\s*[\d,]+(?:\.\d{1,2})?")

# Plain-text report phrases (searched as substrings in lowercased text)
_REPORT_SIGNALS = [
    "inspection report",
    "site report",
    "site visit",
    "field report",
    "field visit",
    "work report",
    "work order",
    "work completed",
    "panel washing",
    "panel cleaning",
    "annual inspection",
    "maintenance report",
    "service report",
    "service summary",
    "service completion",
    "completion report",
    "visit report",
    "daily report",
    "site assessment",
    "site survey",
    "performance report",
    "technician",
    "scope of work",
    "services rendered",
    "job completion",
]

_MAX_CLASSIFY_CHARS = 3000   # first ~2 pages is plenty for a decision

# ── Regex signals for payment notices (checked before invoice signals) ────────
# Any match immediately routes to 'review' without LLM call.
_PAYMENT_NOTICE_SIGNALS = [
    r"payment\s+notice",
    r"payment\s+received",
    r"payment\s+confirmation",
    r"payment\s+advice",
    r"remittance\s+advice",
    r"payment\s+notification",
    r"this\s+is\s+not\s+an\s+invoice",
    r"amount\s+paid",
    r"payment\s+sent",
    r"we\s+have\s+(?:sent|made|processed)\s+(?:a\s+)?payment",
]

#: Classifications that are AR, not AP: an invoice WE issued (the biller is our
#: parent or a portfolio LLC) and a customer's payment TO us. Step 1 routes them
#: to the AR Gmail labels instead of the AP review queue (see _ar_route).
AR_CLASSES = ("ar_invoice", "ar_remittance")

# ── LLM classification prompt ────────────────────────────────────────────────
#
# The text is tracked config (config/prompts/ap_classify_system.md and
# ap_classify_user.md); the company, domain and LLC names are VARIABLES
# filled from tenant config at call time, NOT hardcoded. The literal that used to
# live here still named the open-source placeholders — "Your Company LLC",
# "yourdomain.com", "Entity 1 LLC ... Entity 8 LLC" — so the decisive rule ("is
# the sender one of ours?") could never fire against real documents from Fairhaven
# Solar LLC, Riverton Solar LLC and the rest. Gemini was left guessing, and
# guessed differently each time: the same POS Harborview PDF came back "invoice"
# at 05:08 and "other" at 05:11, and our own outgoing AR invoices were booked as
# AP bills we owe. The model was reasoning correctly; the prompt named the wrong
# companies.

def _our_entities() -> tuple[str, str, list[str]]:
    """(parent company, sender domain, portfolio LLC legal names) from config."""
    from core.config_loader import get_config

    profile = get_config("company-profile") or {}
    tenant  = get_config("tenant") or {}

    parent = (profile.get("company_name") or tenant.get("company_name") or "").strip()
    domain = (tenant.get("oauth_allowed_domain") or "").strip()
    if not domain:
        website = (profile.get("website") or "").strip()
        domain = website.split("//")[-1].strip("/") if website else ""

    # ap-config.json's `llcs` is the authoritative AP-side list and is curated —
    # entities.json can hold non-company rows (site codes, work-in-progress
    # entries) that only add noise to the prompt. Fall back to entities.json so a
    # tenant that has not filled in `llcs` still gets real names.
    names: list[str] = []
    try:
        with open(ap_config_path(), encoding="utf-8") as f:
            names = [str(n) for n in (json.load(f).get("llcs") or [])]
    except Exception:
        names = []
    if not names:
        names = [e.get("legal_name", "")
                 for e in (get_config("entities") or {}).get("entities", [])]
    return parent, domain, [n for n in names if n and "CHANGE_ME" not in n]


def _classify_system_prompt(llcs: list[str] | None = None) -> RenderedPrompt:
    """The classifier's system prompt (config/prompts/ap_classify_system.md),
    with OUR parent company, domain and portfolio LLCs filled from config."""
    parent, domain, entity_names = _our_entities()
    if llcs:
        entity_names = [n for n in llcs if n and "CHANGE_ME" not in n] or entity_names
    return render("ap_classify_system", parent=parent, domain=domain,
                  entity_list="\n".join(f"    {n}" for n in entity_names))


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    """Extract text from first 2 pages of a PDF, up to _MAX_CLASSIFY_CHARS."""
    return _extract_text(pdf_bytes, max_pages=2, max_chars=_MAX_CLASSIFY_CHARS)

def _regex_classify(text_lower: str, raw_text: str) -> tuple[str, str, str]:
    """Fast regex-based pre-filter. Returns (status, classification, reason).

    status:         'invoice' or 'review'
    classification: 'invoice', 'payment_notice', 'report', or 'other'
    """
    # Check payment-notice signals first — these win over any invoice signal
    for pattern in _PAYMENT_NOTICE_SIGNALS:
        if re.search(pattern, text_lower):
            return "review", "payment_notice", f"payment notice signal matched: '{pattern}'"

    # Check strong invoice signals
    for pattern in _STRONG_INVOICE:
        if re.search(pattern, text_lower):
            return "invoice", "invoice", f"strong invoice signal matched: '{pattern}'"

    # Check moderate signals + dollar amounts
    moderate_hits = sum(1 for p in _MODERATE_INVOICE if re.search(p, text_lower))
    dollar_hits = len(_DOLLAR_RE.findall(raw_text))

    if moderate_hits >= 2 or (moderate_hits >= 1 and dollar_hits >= 1):
        return "invoice", "invoice", (
            f"invoice signals: {moderate_hits} moderate keyword(s), "
            f"{dollar_hits} dollar amount(s)"
        )

    # Check report signals
    report_hits = [s for s in _REPORT_SIGNALS if s in text_lower]
    if report_hits:
        return "review", "report", f"report signals detected: {', '.join(report_hits[:4])}"

    return "review", "other", "no invoice or report signals found; routing to _Review for manual review"

def _build_vendor_context(conn, vendor_map: dict) -> dict:
    """Fetch known-vendor context from DB for RAG classification.

    Returns {"known_vendors": [...], "known_domains": [...]} built from past
    AP invoices and the vendor-map. Used as retrieval context for Gemini.
    """
    context: dict = {"known_vendors": [], "known_domains": []}
    try:
        rows = conn.execute(
            "SELECT DISTINCT vendor_name, email_sender FROM invoices "
            "WHERE vendor_name IS NOT NULL LIMIT 60"
        ).fetchall()
        vendors: set[str] = set()
        domains: set[str] = set()
        for r in rows:
            if r["vendor_name"]:
                vendors.add(r["vendor_name"])
            if r["email_sender"]:
                m = re.search(r"@([\w.\-]+)", r["email_sender"])
                if m:
                    domains.add(m.group(1).lower())
        # Merge vendor-map keys (skip placeholder)
        for k in vendor_map:
            if k and not k.startswith("change_me"):
                vendors.add(k.title())
        context["known_vendors"] = sorted(vendors)
        context["known_domains"] = sorted(domains)
    except Exception as exc:
        logger.debug("Could not build vendor context from DB: %s", exc)
    return context

def llm_classify_with_rag(
    text: str,
    sender: str,
    subject: str,
    vendor_context: dict,
) -> tuple[str, str, str]:
    """Gemini 2.5 Flash classification with vendor-context RAG.

    Augments the base system prompt with retrieved vendor/domain lists so the
    model can recognise known senders and apply tighter rules for borderline docs.

    Returns (status, raw_classification, reason) where status is "invoice" or "review"
    and raw_classification preserves the Gemini label (invoice, ar_invoice,
    ar_remittance, payment_notice, ...), or None when the model did not answer —
    each caller decides what an unavailable model means for its stage.
    """
    known_vendors = vendor_context.get("known_vendors", [])
    known_domains = vendor_context.get("known_domains", [])
    parent, domain, _ = _our_entities()

    user = render(
        "ap_classify_user", sender=sender, subject=subject,
        vendor_list="\n".join(f"  - {v}" for v in known_vendors[:40]),
        domain_list=", ".join(known_domains[:20]),
        document_text=text[:2500], parent=parent, domain=domain)

    result = call_gemini_json(_classify_system_prompt(), user, retries=2)

    if result is None:
        return None

    cls    = result.get("classification", "other")
    reason = result.get("reason", "no reason provided")
    vendor = result.get("vendor")
    suffix = f" (identified vendor: {vendor})" if vendor else ""

    if cls == "invoice":
        return "invoice", "invoice", f"Gemini 2.5 Flash confirmed invoice{suffix}: {reason}"
    else:
        return "review", cls, f"Gemini 2.5 Flash → '{cls}'{suffix}: {reason}"

def classify_pdf(
    pdf_bytes: bytes,
    filename: str,
    sender: str = "",
    subject: str = "",
    vendor_context: dict | None = None,
) -> tuple[str, str, str]:
    """Classify a PDF attachment as 'invoice' or 'review'.

    Three-stage pipeline:
      Stage 1 — regex pre-filter (fast, free). Routes clear non-invoices to _Review.
      Stage 2 — Gemini 2.5 Flash with vendor-context RAG (regex-'invoice' hits).
                Catches payment notices, reports, and other non-AP documents that
                look like invoices. Known vendor/domain context improves accuracy.

    Returns (status, raw_classification, reason_string).

    status:             'invoice' or 'review'
    raw_classification: 'invoice', 'ar_invoice', 'ar_remittance', 'payment_notice',
                        'credit_memo', 'report', or 'other'
    """
    raw_text   = _extract_pdf_text(pdf_bytes)
    text_lower = raw_text.lower()

    if not text_lower.strip():
        return "review", "other", "no text extracted — likely a scanned image; routing to _Review"

    # ── Stage 1: Regex pre-filter ────────────────────────────────────────────
    regex_status, regex_cls, regex_reason = _regex_classify(text_lower, raw_text)

    if regex_status == "review" and regex_cls == "payment_notice":
        # A payment-notice phrase says money moved, not WHICH WAY. A customer's
        # remittance to one of our LLCs is AR and belongs under the AR labels;
        # a vendor's "payment received" receipt is not. Only the model can tell
        # payer from payee, so ask it; an unavailable or unsure answer keeps the
        # old verdict (review as payment_notice).
        llm = llm_classify_with_rag(raw_text, sender, subject, vendor_context or {})
        if llm is not None and llm[1] in AR_CLASSES:
            return "review", llm[1], f"{regex_reason}; {llm[2]}"
        # The phrase is often boilerplate on a real bill: a law firm's invoice
        # carries a "remittance advice" tear-off, a trial-support firm's a
        # "payment notice" footer. Those bills were dismissed as notices. When
        # the model reads the whole page and says it is an invoice we owe, it
        # wins; unsure or unavailable still keeps the regex verdict.
        if llm is not None and llm[0] == "invoice" and llm[1] == "invoice":
            return "invoice", "invoice", f"{regex_reason} overruled: {llm[2]}"
        return "review", regex_cls, regex_reason

    if regex_status == "review":
        return "review", regex_cls, regex_reason

    # ── Stage 2: Gemini 2.5 Flash RAG verification ───────────────────────────
    # Regex said "invoice" — verify with the RAG-enhanced LLM to catch
    # payment notices, work-order confirmations, and other borderline docs.
    llm = llm_classify_with_rag(raw_text, sender, subject, vendor_context or {})
    if llm is None:
        return "invoice", "invoice", "LLM unavailable — keeping regex classification"
    llm_status, llm_cls, llm_reason = llm

    if llm_status == "review":
        logger.info("[LLM override] Regex said invoice → LLM says review: %s", llm_reason)
        return "review", llm_cls, llm_reason

    return "invoice", "invoice", f"regex+LLM confirmed: {llm_reason}"

# ── Main ──────────────────────────────────────────────────────────────────────

#: Scan-log verdicts that mean "process this message again": a failed fetch
#: (error), and a message whose saved row has since been deleted (requeued).
RETRY_RESULTS = ("error", "requeued")

#: Latest verdicts that legitimately leave a Completed message with NO invoices
#: row: no PDF (skipped), already handed back (requeued), a human's delete, and a
#: message whose documents were all AR and went to the AR labels (ar_routed).
#: The mailbox-wide requeue sweep must leave these alone, or it re-queues the
#: same AR mail on every run.
NO_ROW_RESULTS = ("skipped", "requeued", "deleted", "ar_routed")


def lost_messages(conn) -> list[tuple[str, str]]:
    """(gmail_message_id, note) for messages the scan log says produced an
    invoice row that no longer exists.

    The bulk "Delete all missing records" action on 2026-10-13/14 removed
    ~219 rows whose PDFs had been filed by hand out of the Inbox; the Gmail
    messages still carry the Completed label, so intake never looks at them
    again and ap_db has no record of 45 invoices it once saved (Acme Pest,
    Bright Line Electric, Ridgeline, Lakeside USD 12 among them). The scan log is
    the only remaining ledger, and it is enough to put them back in the queue.
    """
    rows = conn.execute("""
        SELECT s.gmail_message_id, s.notes
        FROM ap_scan_log s
        WHERE s.id = (SELECT max(id) FROM ap_scan_log x
                      WHERE x.gmail_message_id = s.gmail_message_id)
          AND s.result = 'ok'
          AND s.notes LIKE '%invoice(s) saved%'
          AND s.notes NOT LIKE '0 invoice(s) saved%'
          AND NOT EXISTS (SELECT 1 FROM invoices i
                          WHERE i.gmail_message_id = s.gmail_message_id)
        ORDER BY s.id
    """).fetchall()
    out = []
    for r in rows:
        mid = r["gmail_message_id"] if hasattr(r, "keys") else r[0]
        note = r["notes"] if hasattr(r, "keys") else r[1]
        out.append((mid, note or ""))
    return out


def _latest_verdicts(conn) -> dict[str, str]:
    """gmail_message_id -> latest scan-log result."""
    rows = conn.execute("""
        SELECT s.gmail_message_id, s.result
        FROM ap_scan_log s
        WHERE s.id = (SELECT max(id) FROM ap_scan_log x
                      WHERE x.gmail_message_id = s.gmail_message_id)
    """).fetchall()
    out = {}
    for r in rows:
        mid = r["gmail_message_id"] if hasattr(r, "keys") else r[0]
        res = r["result"] if hasattr(r, "keys") else r[1]
        out[mid] = res
    return out


def _rowless_message_ids(conn, ids: list[str]) -> set[str]:
    """Subset of `ids` with NO invoices row of any status (deleted included:
    a human's soft-delete is a decision, not a loss)."""
    if not ids:
        return set()
    rows = conn.execute(
        "SELECT DISTINCT gmail_message_id FROM invoices WHERE gmail_message_id = ANY(?)",
        (list(ids),)).fetchall()
    have = {(r["gmail_message_id"] if hasattr(r, "keys") else r[0]) for r in rows}
    return {i for i in ids if i not in have}


def completed_without_rows(conn, provider, completed_label: str,
                           max_messages: int = 5000) -> list[tuple[str, str]]:
    """Every message carrying the Completed label that has no invoices row —
    the whole label history, not only what the scan log remembers.

    The scan-log view (`lost_messages`) sees rows intake recorded as saved;
    a message processed before the log existed, or one whose log row was
    'error' and then never retried, is invisible to it. The mailbox is the
    authoritative list of what intake ever finished with. Messages whose
    latest verdict is `skipped` (no PDF attachment) are left alone: re-queuing
    them only re-skips them.
    """
    ids: list[str] = []
    token = None
    while True:
        page = provider.fetch_messages(query="", labels=[completed_label], hydrate=False,
                                       max_results=500, page_token=token,
                                       folder_scope="anywhere")
        ids.extend(m.message_id for m in page.messages)
        token = page.next_page_token
        if not token or len(ids) >= max_messages:
            break
    verdicts = _latest_verdicts(conn)
    rowless = _rowless_message_ids(conn, ids)
    out = []
    for mid in ids:
        if mid not in rowless:
            continue
        v = verdicts.get(mid)
        if v in NO_ROW_RESULTS:
            continue
        out.append((mid, f"Completed, no row, last verdict {v or 'none'}"))
    return out


def requeue_lost(config: dict, dry_run: bool = False, store=None, conn=None,
                 provider=None) -> int:
    """Put messages whose invoice rows were deleted back into the intake queue.

    Removes `Acme-invoice/Completed` (and re-applies the source label) on each
    lost message and records `requeued` in the scan log, so the very next
    fetch — normally the same run, `--requeue-lost` runs before step 1 —
    treats the message as never processed. Combined with
    `--historical-paid-days N`, old settled bills come back as `paid` and
    recent ones re-enter approval. A message leaves the queue again only
    when intake applies the Completed label itself.
    """
    owns_conn = conn is None
    if owns_conn:
        init_db(config)
        conn, dest_db, tmp_db = open_db(config)
    provider = provider or get_gmail_provider(config)
    source_label = config["gmail"]["source_label"]
    completed_label = config["gmail"]["completed_label"]

    lost = lost_messages(conn)
    logger.info("[requeue] %d message(s) saved by intake but absent from invoices", len(lost))
    seen = {m for m, _ in lost}
    try:
        extra = [(m, n) for m, n in completed_without_rows(conn, provider, completed_label)
                 if m not in seen]
    except Exception as exc:
        logger.warning("[requeue] mailbox-wide sweep failed (%s); scan-log view only", exc)
        extra = []
    logger.info("[requeue] %d more Completed message(s) with no row from the mailbox sweep", len(extra))
    lost = lost + extra
    if not lost:
        if owns_conn:
            save_db(conn, dest_db, tmp_db)
        return 0
    if dry_run:
        for mid, note in lost:
            logger.info("[requeue] [DRY RUN] would requeue %s (%s)", mid, note[:60])
        if owns_conn:
            save_db(conn, dest_db, tmp_db)
        return len(lost)

    source_id = get_or_create_label(provider, source_label)
    completed_id = get_or_create_label(provider, completed_label)
    n = 0
    for mid, note in lost:
        try:
            provider.modify_message_labels(mid, add_label_ids=[source_id],
                                           remove_label_ids=[completed_id])
        except Exception as exc:
            logger.warning("[requeue] could not re-label %s: %s", mid, exc)
            continue
        conn.execute(
            "INSERT INTO ap_scan_log (gmail_message_id, result, notes) VALUES (?,?,?)",
            (mid, "requeued", f"row missing; Completed label removed for re-intake (was: {note[:120]})"),
        )
        n += 1
        logger.info("[requeue] %s back in the queue (%s)", mid, note[:60])
    if owns_conn:
        save_db(conn, dest_db, tmp_db)
    return n


def _is_historical(received_at, days, now=None) -> bool:
    """True when the email is older than `days` at intake.

    `days` is None on every scheduled run — only an explicit backfill
    (`--historical-paid-days N`) opts in, so an old invoice a human labels by
    hand still goes through approval. Unparseable dates are NOT historical:
    guessing "paid" is the one mistake this rule must never make.
    """
    if days is None or not received_at:
        return False
    s = str(received_at)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(s)
        except Exception:
            return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (now - dt).days > int(days)


def _scan_log(conn, message_id: str, result: str, notes: str) -> None:
    conn.execute(
        "INSERT INTO ap_scan_log (gmail_message_id, result, notes) VALUES (?,?,?)",
        (message_id, result, notes),
    )


def _ar_route() -> dict[str, list[str]]:
    """AR classification -> the Gmail labels it gets, or {} when AR routing is off.

    An invoice we issued goes under the AR parent + Invoices labels; a customer's
    payment to us under parent + Paid. The names come from mail-routing.json —
    the same tree `scripts/gmail_intake.py` maintains. A tenant without that tree
    (missing or CHANGE_ME names) gets {} and keeps the old behaviour: the
    document becomes a review row, because a document with no row AND no label
    would be reachable from nowhere.
    """
    try:
        from core.gmail_intake import ar_labels
        lab = ar_labels()
    except Exception as exc:
        logger.warning("AR labels unavailable (%s); AR documents stay in review", exc)
        return {}
    need = ("parent", "invoices", "paid")
    if not all(lab.get(k) and "CHANGE_ME" not in lab[k] for k in need):
        return {}
    return {"ar_invoice": [lab["parent"], lab["invoices"]],
            "ar_remittance": [lab["parent"], lab["paid"]]}


def _is_supporting(raw_cls: str, reason: str) -> bool:
    """A non-invoice PDF that rides along with a bill: a site survey, a service
    report, a W-9. Only `report` / `other` with readable text qualify — a
    scanned image (no text) may be a second bill, and a payment notice or a
    credit memo is a document in its own right."""
    return raw_cls in ("report", "other") and not reason.startswith("no text extracted")


# A bill that arrives as a Word file, a spreadsheet or a photo cannot be parsed,
# so it lands in review as a non-PDF row. Under one generic label it looked like
# the rest of the queue's noise and a real O&M invoice (a .docx named
# "INV#<number> <site>.docx", subject "<vendor> Invoice") was dismissed with it.
# A non-PDF attachment that LOOKS like a bill gets its own classification so the
# Review Queue can name it and sort it first.
NON_PDF_INVOICE = "non_pdf_invoice"
NON_PDF_OTHER = "non_pdf_attachment"

_INVOICE_WORDS = re.compile(
    r"invoice|\binv\s*[#_.\-]?\s*\d|\binv#|\bbill\s*(?:#|no\b|number\b)|\bstatement of account\b",
    re.IGNORECASE)
# Clipboard / signature images: a subject saying "invoice" says nothing about them.
_INLINE_IMAGE = re.compile(
    r"^(?:image\d*|outlook-[\w-]+|\d*blob|screenshot[\w\s\-.]*)\.(?:png|jpe?g|gif|bmp)$",
    re.IGNORECASE)
_OOXML_TEXT_PARTS = ("word/document.xml", "xl/sharedStrings.xml")


def _office_text(raw: bytes, max_chars: int = 20000) -> str:
    """Plain text of a .docx / .xlsx (both are zip packages of XML); "" for
    anything else or anything unreadable. Stdlib only — no parsing library."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = set(zf.namelist())
            parts = [zf.read(p)[:max_chars * 4].decode("utf-8", "replace")
                     for p in _OOXML_TEXT_PARTS if p in names]
    except Exception:
        return ""
    text = re.sub(r"<[^>]+>", " ", " ".join(parts))
    return re.sub(r"\s+", " ", text)[:max_chars]


def non_pdf_invoice_signal(fname: str, subject: str, raw: bytes = b"") -> str | None:
    """Why a non-PDF attachment may be a bill, or None.

    The filename and an Office document's own text are evidence about the
    file. The email subject is evidence about the message, so it is not used
    for a clipboard or signature image (``image001.png``) riding on a reply."""
    if _INVOICE_WORDS.search(fname or ""):
        return "filename looks like an invoice"
    text = _office_text(raw) if raw else ""
    if text and _INVOICE_WORDS.search(text):
        return "document text mentions an invoice"
    if _INVOICE_WORDS.search(subject or "") and not _INLINE_IMAGE.match(fname or ""):
        return "email subject mentions an invoice"
    return None


def _ingest_message(conn, provider, store, message_id: str, *, vendor_context: dict,
                    vendor_map: dict, inbox_folders: list, inbox_root: str,
                    review_folder: str, unmatched_folder: str, dry_run: bool,
                    historical_days: int | None, ack_labels: set | None = None,
                    ar_route: dict | None = None) -> int:
    """Everything step 1 does for ONE message EXCEPT the Gmail label.

    Writes the message's invoice rows and its scan-log row and returns the
    number of rows it saved. The caller runs this inside ``per_item`` and
    COMMITS before labelling — "commit, then acknowledge" (D3). The label is what
    drops a message out of the intake queue, so labelling first meant a run cut
    short at message 150 of 200 left 150 messages labelled Completed with PDFs
    in Drive and no rows in ap_db; nothing re-queued them.

    A provider error while reading the attachments propagates (the caller
    records ``error`` and the message is retried). It used to be swallowed into
    "no attachments", which labelled the message and lost it for good.

    Every PDF is classified BEFORE any is acted on, because two routes depend on
    the whole message (2026-12-11, 213 review rows that were nearly all noise):

    * an AR document (``AR_CLASSES``) gets no row and no Drive copy; its AR
      label names are added to ``ack_labels`` for the caller to apply with the
      Completed label, after the commit — AR mail belongs under the AR labels,
      not in the AP review queue (~90 rows were our own PPA invoices and
      customer remittances);
    * when the message carries a bill, its readable report/other PDFs are
      SUPPORTING documents (site surveys beside a vendor's invoice — 47 rows)
      and are noted in the scan log instead of becoming review rows. They stay
      in the email, which the invoice row names by ``gmail_message_id``.
    """
    ar_route = _ar_route() if ar_route is None else ar_route
    saved = 0
    meta = get_email_metadata(provider, message_id)
    pdfs, others = collect_attachments_detailed(provider, message_id)

    if not pdfs and not others:
        logger.warning("No attachments in message %s (subject: %s)", message_id, meta["subject"])
        if not dry_run:
            _scan_log(conn, message_id, "skipped", "No PDF attachments found")
        return 0

    if not pdfs:
        # Attachments exist and none is a PDF: a JPG/DOCX scan or a ZIP with no
        # PDF in it. That is an invoice a human has to look at, not "no PDF".
        possible = 0
        for fname, mime, raw in others:
            review_path = save_invoice_to_inbox(
                store, inbox_root, review_folder, fname, raw, dry_run,
                resolve_folder=False)
            signal = non_pdf_invoice_signal(fname, meta["subject"], raw)
            if signal:
                possible += 1
                cls = NON_PDF_INVOICE
                note = (f"Possible invoice, not a PDF ({mime}): {signal}. Open it "
                        f"and enter the invoice by hand, or dismiss.")
            else:
                cls = NON_PDF_OTHER
                note = (f"Attachment is not a PDF ({mime}) — open it and enter the "
                        f"invoice by hand, or dismiss.")
            logger.info("[_Review] %s (%s) — not a PDF%s", fname, mime,
                        f"; possible invoice ({signal})" if signal else "")
            if not dry_run:
                conn.execute("""
                    INSERT INTO invoices
                        (gmail_message_id, gmail_thread_id, email_sender, email_subject,
                         email_received_at, attachment_filename, attachment_mime,
                         inbox_path, status, classification, error_message, fetched_at,
                         content_sha256)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (gmail_message_id, attachment_filename) DO NOTHING
                """, (
                    message_id, meta["thread_id"], meta["sender"], meta["subject"],
                    meta["received_at"], fname, mime, review_path,
                    "review", cls, note,
                    datetime.now(timezone.utc).isoformat(), content_sha256(raw),
                ))
                saved += 1
        if not dry_run:
            _scan_log(conn, message_id, "ok",
                      f"0 invoice(s) saved; {len(others)} non-PDF attachment(s) "
                      f"routed to {review_folder}"
                      + (f" ({possible} possible invoice(s))" if possible else ""))
        return saved

    invoice_count = 0
    review_count = 0
    dup_count = 0
    ar_docs: list[tuple[str, str]] = []
    supporting: list[tuple[str, str]] = []
    vendor_name = guess_vendor_from_email(meta["sender"], meta["subject"])

    classified = []
    for filename, pdf_bytes in pdfs:
        status, raw_cls, reason = classify_pdf(
            pdf_bytes, filename,
            sender=meta.get("sender", ""),
            subject=meta.get("subject", ""),
            vendor_context=vendor_context,
        )
        logger.info(
            "[classify] %s → %s [%s] (%s)", filename, status.upper(), raw_cls, reason
        )
        classified.append((filename, pdf_bytes, status, raw_cls, reason))
    has_invoice = any(c[2] == "invoice" for c in classified)

    for filename, pdf_bytes, status, raw_cls, reason in classified:
        sha = content_sha256(pdf_bytes)

        if status != "invoice" and raw_cls in ar_route:
            logger.info("[AR] %s — %s; routed to %s", filename, reason, ar_route[raw_cls])
            ar_docs.append((filename, raw_cls))
            if ack_labels is not None:
                ack_labels.update(ar_route[raw_cls])
            continue

        if status != "invoice" and has_invoice and _is_supporting(raw_cls, reason):
            logger.info("[supporting] %s [%s] rides with the bill in this email", filename, raw_cls)
            supporting.append((filename, raw_cls))
            continue

        if status == "invoice":
            # Use AI vendor identifier with PDF text for better matching
            pdf_text = _extract_pdf_text(pdf_bytes)
            vendor_name, vendor_conf = identify_vendor_for_intake(
                meta["sender"], meta["subject"],
                pdf_text=pdf_text, vendor_map=vendor_map,
            )
            # Fall back to regex guess if AI confidence is very low
            if vendor_conf < 0.3:
                vendor_name = guess_vendor_from_email(meta["sender"], meta["subject"])
            logger.info(
                "[vendor] AI: '%s' (%.2f) for %s",
                vendor_name, vendor_conf, filename,
            )

            # Duplicate guard #1 — identical BYTES. The same document re-sent in
            # a new email (a new gmail_message_id sidesteps the ON CONFLICT
            # below) is skipped whatever its status: a filed or paid copy
            # included, since re-ingesting it would queue a second payable.
            # Filename + sender domain could not do this job: a vendor who
            # sends `Invoice.pdf` every month lost November while October was
            # still pending.
            _same = conn.execute(
                "SELECT id, status FROM invoices WHERE content_sha256 = ? "
                "ORDER BY id LIMIT 1", (sha,),
            ).fetchone()
            if _same:
                _id = _same["id"] if hasattr(_same, "__getitem__") else _same[0]
                _st = _same["status"] if hasattr(_same, "__getitem__") else _same[1]
                logger.warning("[skip-dup] %s is byte-identical to invoice id=%s status=%s",
                               filename, _id, _st)
                dup_count += 1
                continue

            # Duplicate guard #2 — same filename from the same sender domain
            # as a row still moving through the pipeline, but DIFFERENT bytes
            # (or a legacy row with no hash). That is more likely next month's
            # bill than a repeat, so it is ingested and ANNOTATED rather than
            # dropped; Step 2's vendor + invoice-number check is the real test.
            # Also matches a manual-import row ('manual:<hash>', NULL sender)
            # for the same VENDOR.
            intake_note = None
            _sender_domain = meta.get("sender", "").split("@")[-1].lower()
            _near = conn.execute(
                "SELECT id, status FROM invoices "
                "WHERE attachment_filename = %s "
                f"  AND status IN {sql_in(ACTIVE_STATUSES)} "
                "  AND (email_sender ILIKE %s "
                "       OR (gmail_message_id LIKE 'manual:%' AND vendor_name = %s))",
                (filename, f"%@{_sender_domain}", vendor_name),
            ).fetchone()
            if _near:
                _id = _near["id"] if hasattr(_near, "__getitem__") else _near[0]
                _st = _near["status"] if hasattr(_near, "__getitem__") else _near[1]
                intake_note = (f"Same filename as invoice #{_id} (status {_st}) from this "
                               f"sender but different content — ingested as a new invoice; "
                               f"check it is not a duplicate.")
                logger.warning("[same-name] %s from %s: %s", filename, _sender_domain, intake_note)

            inbox_path = save_invoice_to_inbox(
                store, inbox_root, vendor_name, filename, pdf_bytes, dry_run,
                subject=meta.get("subject", ""), pdf_text=pdf_text,
                folders=inbox_folders,
                fallback_folder=unmatched_folder,
            )
            if not dry_run:
                is_hist = _is_historical(meta["received_at"], historical_days)
                if is_hist:
                    logger.info("[historical] %s received %s — older than %sd; "
                                "will be marked paid after parse",
                                filename, meta["received_at"], historical_days)
                conn.execute("""
                    INSERT INTO invoices
                        (gmail_message_id, gmail_thread_id, email_sender, email_subject,
                         email_received_at, attachment_filename, attachment_mime,
                         inbox_path, vendor_name, vendor_match_score, status,
                         classification, fetched_at, historical,
                         content_sha256, intake_note)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (gmail_message_id, attachment_filename) DO NOTHING
                """, (
                    message_id,
                    meta["thread_id"],
                    meta["sender"],
                    meta["subject"],
                    meta["received_at"],
                    filename,
                    "application/pdf",
                    inbox_path,
                    vendor_name,
                    vendor_conf,
                    "fetched",
                    raw_cls,
                    datetime.now(timezone.utc).isoformat(),
                    is_hist,
                    sha,
                    intake_note,
                ))
                saved += 1
            invoice_count += 1
        else:
            # Non-invoice PDF (report, field visit, inspection, etc.)
            # Save to _Review folder AND track in DB for Review Queue visibility.
            review_path = save_invoice_to_inbox(
                store, inbox_root, review_folder, filename, pdf_bytes, dry_run,
                resolve_folder=False,   # destination already decided
            )
            logger.info("[_Review] %s — %s", filename, reason)
            if not dry_run:
                conn.execute("""
                    INSERT INTO invoices
                        (gmail_message_id, gmail_thread_id, email_sender, email_subject,
                         email_received_at, attachment_filename, attachment_mime,
                         inbox_path, status, classification, error_message, fetched_at,
                         content_sha256)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (gmail_message_id, attachment_filename) DO NOTHING
                """, (
                    message_id,
                    meta["thread_id"],
                    meta["sender"],
                    meta["subject"],
                    meta["received_at"],
                    filename,
                    "application/pdf",
                    review_path,
                    "review",
                    raw_cls,
                    reason,
                    datetime.now(timezone.utc).isoformat(),
                    sha,
                ))
            review_count += 1

    # Audit log — the LAST write for the message, so it exists only if every row
    # before it was written; the caller commits it together with them.
    if not dry_run:
        notes = f"{invoice_count} invoice(s) saved for vendor '{vendor_name}'"
        if review_count:
            notes += f"; {review_count} PDF(s) routed to {review_folder}"
        if dup_count:
            notes += f"; {dup_count} duplicate(s) skipped"
        if ar_docs:
            notes += ("; AR, routed to the AR labels: "
                      + ", ".join(f"{f} [{c}]" for f, c in ar_docs))
        if supporting:
            notes += ("; supporting attachment(s) left in the email: "
                      + ", ".join(f"{f} [{c}]" for f, c in supporting))
        # A message that was ONLY AR leaves no row by design; say so, so the
        # mailbox-wide requeue sweep (NO_ROW_RESULTS) does not hand it back.
        result = "ar_routed" if ar_docs and not saved and not review_count and not dup_count else "ok"
        _scan_log(conn, message_id, result, notes)
    return saved


def fetch_invoices(config: dict, dry_run: bool = False, max_emails: int = None, store=None,
                   historical_days: int | None = None) -> int:
    """Run step 1. Returns number of new invoices saved."""

    store = get_or_default_store(store)
    init_db(config)
    conn, dest_db, tmp_db = open_db(config)

    provider = get_gmail_provider(config)

    source_label = config["gmail"]["source_label"]
    completed_label = config["gmail"]["completed_label"]
    inbox_root = config["paths"]["inbox_folder"]
    review_folder = config["paths"].get("review_folder", "_Review")
    # Unmatched-vendor INVOICES get their own folder, so _Review keeps meaning
    # "a document a human should look at" rather than "a payable bill we could
    # not route". Default _Unmatched; override with paths.unmatched_folder.
    from _common import UNMATCHED_FOLDER
    unmatched_folder = config["paths"].get("unmatched_folder", UNMATCHED_FOLDER)
    max_n = max_emails or config["gmail"].get("max_emails_per_run", 50)

    # Curated vendor folders, listed once per run — matching targets this set and
    # never creates new folders, so the deduplicated tree stays deduplicated.
    from _common import list_vendor_folders
    _inbox_folders = list_vendor_folders(
        store, inbox_root, exclude=(review_folder, unmatched_folder))
    logger.info("[folder] %d existing vendor folders under %s", len(_inbox_folders), inbox_root)

    # Build vendor context once — used by Gemini RAG classifier for every PDF
    vendor_map_file = _vendor_map_path()
    try:
        with open(vendor_map_file) as _f:
            _vendor_map = json.load(_f).get("vendor_map", {})
    except Exception:
        _vendor_map = {}
    vendor_context = _build_vendor_context(conn, _vendor_map)
    logger.info(
        "Vendor context: %d known vendors, %d known domains",
        len(vendor_context["known_vendors"]),
        len(vendor_context["known_domains"]),
    )

    # Get label IDs
    completed_label_id = None
    if not dry_run:
        completed_label_id = get_or_create_label(provider, completed_label)

    # AR routing is decided once per run. AR keeps its inbox placement
    # (mail-routing ar.keep_in_inbox) but the AP filter archived the message, so
    # on Gmail an AR-routed message also gets INBOX back. INBOX is a Gmail
    # system label; Graph has no such category.
    ar_route = _ar_route()
    _restore_inbox = False
    if ar_route:
        try:
            from core.gmail_intake import ar_keeps_inbox
            from core.config_loader import get_config as _gc
            _restore_inbox = (ar_keeps_inbox() and
                              (_gc("tenant").get("mail_provider") or "gmail").lower() == "gmail")
        except Exception:
            _restore_inbox = False
    _label_ids: dict[str, str] = {}

    def _label_id(name: str) -> str:
        if name not in _label_ids:
            _label_ids[name] = get_or_create_label(provider, name)
        return _label_ids[name]

    # The work queue, expressed structurally rather than as a Gmail query
    # string. "tagged <src>, not yet tagged <src>/Completed" is the same
    # question on both backends, but not the same syntax: Gmail wants
    # `label:X -label:X/Completed`, Graph has neither `label:` nor leading-minus
    # negation and needs an OData $filter over categories. Each provider
    # compiles its own dialect, so this stays provider-neutral.
    logger.info("Searching mailbox: labels=%s exclude=%s", source_label, completed_label)

    # Page through the result set. Gmail caps a single response well below
    # maxResults and signals the rest with nextPageToken; a single unpaginated
    # call therefore returns only the NEWEST slice. Because a message is only
    # dropped from this query once it gets the Completed label, anything past
    # that first page is never processed and never labelled — it is starved
    # permanently, and silently, as newer mail keeps arriving ahead of it.
    messages: list = []
    page_token = None
    while len(messages) < max_n:
        # Providers signal continuation via next_page_token (MailSearchResult).
        page = provider.fetch_messages(
            labels=[source_label],
            exclude_labels=[completed_label],
            max_results=min(500, max_n - len(messages)),
            page_token=page_token,
        )
        messages.extend(page.messages)
        page_token = page.next_page_token
        if not page_token:
            break

    # Oldest first: a backlog should drain from the front, and if a run is cut
    # short the mail left behind is the newest — which the next run sees anyway.
    messages.reverse()
    logger.info("Found %d email(s) to process", len(messages))
    if page_token:
        logger.warning(
            "More than max_emails_per_run (%d) match — %d left for the next run.",
            max_n, max_n,
        )

    saved_count = 0

    for msg_ref in messages:
        message_id = msg_ref.message_id

        # Deduplication. Two things this must NOT do, both of which it used to:
        #
        #  1. Skip a message that previously ERRORED. An error is a reason to
        #     retry, not a reason to give up forever — recording it and then
        #     treating it as done is how a failed fetch becomes a lost invoice.
        #  2. `continue` before the Completed label is applied. A run that died
        #     between the scan-log write and the label call left the message
        #     matching this query permanently: skipped by dedup on every
        #     subsequent run, so never labelled, so never dropped from the
        #     query. 23 of 29 pending messages were stuck exactly like that.
        prior = conn.execute(
            "SELECT result FROM ap_scan_log WHERE gmail_message_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        if prior is not None:
            prior_result = prior["result"] if hasattr(prior, "keys") else prior[0]
            if prior_result not in RETRY_RESULTS:
                logger.debug("Skipping already-processed message %s", message_id)
                # Self-heal: make sure it actually carries the label, so it
                # leaves the query instead of being re-examined every run.
                if not dry_run and completed_label_id:
                    try:
                        provider.modify_message_labels(
                            message_id,
                            add_label_ids=[completed_label_id],
                        )
                    except Exception as exc:
                        logger.warning("Could not re-label %s: %s", message_id, exc)
                continue
            logger.info("Retrying message %s after a previous error", message_id)

        # One message = one SAVEPOINT = one commit, and the Gmail label comes
        # LAST (D3, "commit, then acknowledge"). The label is what removes the
        # message from the intake query, so it must never precede the commit of
        # the rows it stands for: a run cut off at message 150 of 200 used to
        # leave 150 messages labelled Completed with PDFs in Drive and no rows.
        # A crash between the commit and the label leaves a scan-log 'ok' row
        # and no label, which the self-heal branch above repairs next run.
        ack: set[str] = set()
        with per_item(conn, "ap_msg") as item:
            saved_now = _ingest_message(
                conn, provider, store, message_id,
                vendor_context=vendor_context, vendor_map=_vendor_map,
                inbox_folders=_inbox_folders, inbox_root=inbox_root,
                review_folder=review_folder, unmatched_folder=unmatched_folder,
                dry_run=dry_run, historical_days=historical_days,
                ack_labels=ack, ar_route=ar_route,
            )
        if item.error is not None:
            logger.error("Error processing message %s: %s", message_id, item.error,
                         exc_info=item.error)
            if not dry_run:
                _scan_log(conn, message_id, "error", str(item.error))
                conn.commit()
            continue
        if dry_run:
            continue
        conn.commit()
        saved_count += saved_now

        if completed_label_id:
            try:
                add_ids = [completed_label_id]
                if ack:
                    # AR documents: the AR labels arrive with the Completed
                    # label, after the commit, in ONE call — never before.
                    add_ids += [_label_id(n) for n in sorted(ack)]
                    if _restore_inbox:
                        add_ids.append("INBOX")
                provider.modify_message_labels(message_id, add_label_ids=add_ids)
                logger.info("Labelled message %s as %s%s", message_id, completed_label,
                            f" + AR {sorted(ack)}" if ack else "")
            except Exception as exc:
                # The rows are committed; the next run's self-heal re-applies it.
                logger.warning("Could not label %s Completed (will self-heal): %s",
                               message_id, exc)

    if not dry_run:
        save_db(conn, dest_db, tmp_db)
    else:
        conn.close()

    logger.info("Step 1 complete: %d new invoice(s) fetched", saved_count)
    return saved_count

def refetch_missing(config: dict, dry_run: bool = False, store=None) -> int:
    """Re-download PDFs from Gmail for error-status invoices where the file is missing from Drive.

    Finds invoices with status='error' where error_message contains 'not found',
    re-fetches the Gmail attachment, saves to the correct vendor folder (using the
    domain-based guess, not the display name), updates inbox_path, and resets status
    to 'fetched' so the pipeline can continue.

    Returns count of invoices successfully recovered.
    """
    store = get_or_default_store(store)
    conn, dest_db, tmp_db = open_db(config)
    provider = get_gmail_provider(config)
    inbox_root = config["paths"]["inbox_folder"]

    rows = conn.execute("""
        SELECT id, gmail_message_id, email_sender, attachment_filename, inbox_path, error_message
        FROM invoices
        WHERE status = 'error'
          AND (error_message LIKE '%not found%' OR error_message LIKE '%PDF%')
          AND gmail_message_id IS NOT NULL
    """).fetchall()

    if not rows:
        logger.info("No error invoices with missing PDFs found.")
        conn.close()
        return 0

    logger.info("Found %d invoice(s) to refetch.", len(rows))
    recovered = 0

    for row in rows:
        inv_id = row["id"]
        message_id = row["gmail_message_id"]
        sender = row["email_sender"] or ""
        orig_filename = row["attachment_filename"] or ""
        old_path = row["inbox_path"] or ""

        logger.info("Refetching invoice id=%d gmail_message_id=%s", inv_id, message_id)

        try:
            meta = get_email_metadata(provider, message_id)
            vendor_guess = guess_vendor_from_email(meta["sender"] or sender, meta["subject"])
            attachments = collect_attachments(provider, message_id)

            if not attachments:
                logger.warning("No attachments found in message %s — skipping", message_id)
                continue

            # Match by original filename (or first attachment if only one)
            match = next(
                (a for a in attachments if a[0] == orig_filename),
                attachments[0] if len(attachments) == 1 else None
            )
            if match is None:
                logger.warning(
                    "Could not match attachment '%s' in message %s (found: %s)",
                    orig_filename, message_id, [a[0] for a in attachments]
                )
                continue

            filename, pdf_bytes = match
            if not dry_run:
                new_path = save_invoice_to_inbox(
                    store, inbox_root, vendor_guess, filename, pdf_bytes, dry_run=False
                )
                conn.execute(
                    "UPDATE invoices SET status='fetched', inbox_path=?, error_message=NULL WHERE id=?",
                    (new_path, inv_id)
                )
                logger.info("Recovered id=%d: %s → %s", inv_id, old_path, new_path)
            else:
                logger.info("[dry-run] Would save id=%d to %s/%s/%s",
                            inv_id, inbox_root, vendor_guess, filename)
            recovered += 1

        except Exception as exc:
            logger.error("Failed to refetch invoice id=%d: %s", inv_id, exc, exc_info=True)

    if not dry_run:
        save_db(conn, dest_db, tmp_db)
    else:
        conn.close()

    logger.info("Refetch complete: %d/%d invoice(s) recovered.", recovered, len(rows))
    return recovered

# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Step 1 — Fetch invoice emails from Gmail")
    parser.add_argument("--dry-run", action="store_true", help="Preview only; no files saved")
    parser.add_argument("--max", type=int, help="Max emails to process")
    parser.add_argument("--config", default=ap_config_path(), help="Config file path")
    parser.add_argument("--refetch-missing", action="store_true",
                        help="Re-download PDFs for error invoices where file is missing from Drive")
    args = parser.parse_args()

    with open(args.config) as f:
        config = json.load(f)

    if args.refetch_missing:
        n = refetch_missing(config, dry_run=args.dry_run)
        sys.exit(0 if n >= 0 else 1)

    n = fetch_invoices(config, dry_run=args.dry_run, max_emails=args.max)
    sys.exit(0 if n >= 0 else 1)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
