#!/usr/bin/env python3
"""
7-vendor-correspondence.py -- Match vendor email to open tickets (closeout intelligence).

Runs after 6-vendor-reports.py and before 2-triage.py. Reads the O&M mailbox
through the mail provider (Gmail API under service-account delegation in
production) and asks a different question than intake does: not "is this a
NEW site issue?" but "which OPEN ticket does this message prove something
about?".

Why it exists. Vendor dispatch emails are drafts a human sends, and the human
often writes their own email instead — so the real conversation runs in
threads the pipeline never created. The thread monitor follows only tickets
with a `gmail_thread_id`, and intake discards service reports, completion
notes, invoices and payment confirmations as "not a site issue" (627 of 627
messages in the 60 days to 2026-11-09). Pine Hollow's wasp remediation was
performed (service report 08-04, residual spray 08-11), invoiced (#2500417)
and paid (09-03) while nine tickets sat DISPATCHED with "no vendor reply".

What it writes, per matched message (idempotent on (ticket, message)):
  * an `incident_evidence` row — the proof a human sees next to Close;
  * `gmail_thread_id` on a ticket that has none, so 4-monitor-threads follows
    the real conversation from now on;
  * service_report / completion -> vendor_confirmed=1 (+ status
    VENDOR_CONFIRMED). 2-triage's Check 4 then moves a non-telemetry ticket to
    PENDING_CLOSEOUT — never CLOSED: PENDING_CLOSEOUT keeps intake's
    one-open-ticket-per-(site, trade) merge rule active, so a late "any update
    on the wasps?" merges instead of opening a fresh ticket;
  * invoice -> the AP intake label (ap-config gmail.source_label, default
    Acme-invoice) is applied to the message, so step1_fetch files it. Vendors
    who bill through an internal Google Group ("'Acme Pest' via Operations
    <operations@<tenant-domain>>") never reached AP: intake excludes the internal
    domain and the group never carried the label.

Everything is recorded in om_scan_log (source_type='vendor_correspondence')
so a message is classified once. A failed classification is not a verdict
and is retried next run.

Usage:
  python scripts/7-vendor-correspondence.py                 # last 7 days
  python scripts/7-vendor-correspondence.py --days 365      # backfill
  python scripts/7-vendor-correspondence.py --dry-run       # classify, write nothing
  python scripts/7-vendor-correspondence.py --no-label      # never touch labels
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)

from core.config_loader import module_config_path  # noqa: E402
from core.prompts import render as render_prompt  # noqa: E402
from core.mail_text import (  # noqa: E402
    CONSUMER_DOMAINS as _CONSUMER_DOMAINS,
    relay_original_name as _relay_original_name,
    strip_quoted_history, vendor_for_sender, vendor_identity,
)
from core.site_resolver import resolve_site as _core_resolve_site  # noqa: E402
from db.connection import get_connection  # noqa: E402

SCAN_SOURCE = "vendor_correspondence"

KINDS = ("proposal", "scheduling", "service_report", "completion", "invoice",
         "payment_confirmation", "statement", "question", "other")

#: Kinds that mean the vendor performed the work.
CONFIRMING_KINDS = ("service_report", "completion")

CONSUMER_DOMAINS = _CONSUMER_DOMAINS

#: Upper bound on one run's scan; the window is days, so this is a runaway guard.
MAX_SCAN_MESSAGES = 1500

# Prompt text is tracked config (config/prompts/om_vendor_correspondence*.md).
_SYSTEM = render_prompt("om_vendor_correspondence")


# ── Reuse intake helpers (one definition: 6-vendor-reports.py) ──────────────

def _intake():
    """Load 6-vendor-reports.py as a module (for ``internal_domain`` only —
    quoted-history stripping and site resolution now live in core/)."""
    from core.script_loader import load_script
    return load_script(os.path.join(SCRIPT_DIR, "6-vendor-reports.py"),
                       "om_vendor_reports_shared")


strip_quoted = strip_quoted_history
resolve_site = _core_resolve_site


def internal_domain() -> str:
    return _intake().internal_domain()


# ── Vendor identity ─────────────────────────────────────────────────────────

def load_vendors(conn) -> list[dict]:
    """Dispatch vendors with a usable address. Monitoring providers are
    excluded: their mail is telemetry, which enters through 1-parse."""
    rows = conn.execute("""
        SELECT vendor_id, company_name, specialty, dispatch_email
        FROM vendor_contacts
        WHERE dispatch_email IS NOT NULL AND dispatch_email != ''
          AND COALESCE(specialty, '') != 'Monitoring/Software'
        ORDER BY vendor_id
    """).fetchall()
    out = []
    for r in rows:
        out.append(vendor_identity(r["vendor_id"], r["company_name"],
                                   r["dispatch_email"], r["specialty"]))
    return out


# One definition in core/mail_text.py; names kept for callers and tests.
relay_original_name = _relay_original_name
match_vendor = vendor_for_sender


def build_query(vendors: list[dict]) -> str:
    """Provider query selecting mail FROM any dispatch vendor.

    ``from:`` is the one operator both backends honour, and on both it matches
    the display name as well as the address — which is what catches a Google
    Group relay (``from:"Acme Pest"`` matches ``'Acme Pest' via
    Operations``). Consumer domains get the exact address, never the domain.
    """
    terms: list[str] = []
    seen: set[str] = set()
    for v in vendors:
        key = v["address"] if v["consumer"] else v["domain"]
        if key and key not in seen:
            seen.add(key)
            terms.append(f"from:{key}")
        name = v["company_name"]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            terms.append(f'from:"{name}"')
    return " OR ".join(terms)


# ── Classification ──────────────────────────────────────────────────────────

def _normalise_result(raw) -> dict | None:
    """Accept the envelopes the model actually returns.

    One definition: ``6-vendor-reports.normalise_result`` (the 2026-11-09
    backfill died 220 s in on a top-level LIST for one message of ~150). A list
    is unwrapped to its first object; anything else is "no verdict" and the
    message is retried next run.
    """
    return _intake().normalise_result(raw)


def classify(subject: str, sender: str, body: str, vendor_name: str):
    from core.gemini_helper import call_gemini_json
    user = render_prompt("om_vendor_correspondence_user", vendor_name=vendor_name,
                         sender=sender, subject=subject, body=body[:3000])
    try:
        # None (not {}) on failure: a failed call is not a verdict and must retry.
        return _normalise_result(call_gemini_json(_SYSTEM, user, retries=1))
    except Exception as exc:
        print(f"    (!) classification failed: {exc}")
        return None


def _parse_msg_date(value) -> datetime | None:
    if not value:
        return None
    s = str(value)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = parsedate_to_datetime(s)
        except Exception:
            return None
    # Convert to UTC BEFORE dropping the offset. Stripping it kept the sender's
    # wall clock: a report sent 16:30 -0800 compared as 16:30 against a dispatch
    # stamped 20:00 UTC the same day and was judged "older than its dispatch",
    # so a real completion was filed as evidence only.
    if dt.tzinfo:
        from datetime import timezone
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _parse_date(value) -> str | None:
    s = (value or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def _amount(value) -> float | None:
    if value in (None, "", "null"):
        return None
    try:
        return float(str(value).replace("$", "").replace(",", ""))
    except ValueError:
        return None


# ── Ticket matching ─────────────────────────────────────────────────────────

def candidate_tickets(conn, vendor: dict, site_id, msg_dt: datetime | None) -> list:
    """Open tickets this vendor's message can be evidence for.

    With a known site: that site's open tickets assigned to the vendor, or of
    the vendor's trade. Without one: the vendor's assigned open tickets, but
    only if they all sit at ONE site — an unlocated message that could belong
    to two sites is left alone rather than guessed.

    A ticket must predate the message (one day of slack for detection lag):
    an August service report is not evidence for a November PM ticket.
    """
    cutoff = ((msg_dt or datetime.now()) + timedelta(days=1)).isoformat()
    if site_id:
        rows = conn.execute("""
            SELECT * FROM incident_tracker
            WHERE status NOT IN ('CLOSED', 'RESOLVED')
              AND site_id = ?
              AND (vendor_id = ? OR work_category = ?)
              AND detected_at::timestamptz <= ?::timestamptz
            ORDER BY incident_id
        """, (site_id, vendor["vendor_id"], vendor["specialty"], cutoff)).fetchall()
        return list(rows)
    rows = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status NOT IN ('CLOSED', 'RESOLVED')
          AND vendor_id = ?
          AND detected_at::timestamptz <= ?::timestamptz
        ORDER BY incident_id
    """, (vendor["vendor_id"], cutoff)).fetchall()
    sites = {r["site_id"] for r in rows}
    return list(rows) if len(sites) == 1 else []


def already_linked(conn, incident_id: int, message_id: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM incident_evidence WHERE incident_id = ? AND message_id = ?",
        (incident_id, message_id)).fetchone())


def record_evidence(conn, inc, msg, kind: str, vendor: dict, fields: dict) -> bool:
    """One row per (ticket, message). Returns False when it already existed."""
    if already_linked(conn, inc["incident_id"], msg.message_id):
        return False
    conn.execute("""
        INSERT INTO incident_evidence
            (incident_id, message_id, thread_id, kind, vendor_id, sender, subject,
             message_date, service_date, invoice_number, amount_usd, summary, confidence)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (incident_id, message_id) DO NOTHING
    """, (inc["incident_id"], msg.message_id, msg.thread_id or None, kind,
          vendor["vendor_id"], (msg.from_ or "")[:200], (msg.subject or "")[:300],
          fields.get("message_date"), fields.get("service_date"),
          (fields.get("invoice_number") or None), fields.get("amount_usd"),
          (fields.get("summary") or "")[:300], fields.get("confidence")))
    return True


def _row_get(row, key, default=None):
    try:
        v = row[key]
    except (KeyError, IndexError):
        return default
    return default if v is None else v


def dispatched_before(inc, msg_dt: datetime | None) -> bool:
    """True only when the ticket was dispatched BEFORE the message was written.

    A service report can only prove the work for a ticket the vendor had been
    asked to do. Production 2026-11-09: tickets 153, 258, 259, 260 and 325 were
    "confirmed" by service reports dated before their dispatch date, because
    the only date rule was "ticket predates message" (detection, not dispatch).
    A ticket with no recorded dispatch, or an unparseable date, cannot be
    shown to predate the message, so it is not confirmed.
    """
    sent = _parse_msg_date(_row_get(inc, "dispatch_email_sent_at"))
    if sent is None or msg_dt is None:
        return False
    return sent <= msg_dt


def is_telemetry(inc) -> bool:
    return (_row_get(inc, "origin", "alsoenergy") or "alsoenergy") == "alsoenergy"


#: Only a ticket the vendor has actually been asked to work is confirmable.
#: Never MONITORING: Dispatch Action 1 selects MONITORING only, so promoting
#: one to VENDOR_CONFIRMED means it is never dispatched.
CONFIRMABLE_STATUSES = ("DISPATCHED", "PARTS_PENDING")


def apply_effects(conn, inc, msg, kind: str, fields: dict,
                  allow_confirm: bool = True) -> list[str]:
    """Lifecycle effects of one piece of evidence. Returns what changed.

    ``allow_confirm=False`` records the evidence and the thread link only —
    used when one message could belong to several telemetry tickets.
    """
    changed: list[str] = []
    iid = inc["incident_id"]
    when = fields.get("message_date") or datetime.now().isoformat()
    msg_dt = _parse_msg_date(fields.get("message_date"))

    # The real conversation, so the thread monitor follows it from here.
    if msg.thread_id and not inc["gmail_thread_id"]:
        conn.execute("UPDATE incident_tracker SET gmail_thread_id = ?, "
                     "updated_at = CURRENT_TIMESTAMP WHERE incident_id = ?",
                     (msg.thread_id, iid))
        changed.append("thread linked")

    conn.execute("""
        UPDATE incident_tracker
        SET last_vendor_reply_at = COALESCE(?, last_vendor_reply_at),
            updated_at = CURRENT_TIMESTAMP
        WHERE incident_id = ? AND (last_vendor_reply_at IS NULL OR last_vendor_reply_at < ?)
    """, (when, iid, when))

    if (kind in CONFIRMING_KINDS and allow_confirm
            and inc["status"] in CONFIRMABLE_STATUSES
            and dispatched_before(inc, msg_dt)):
        if not inc["vendor_confirmed"]:
            conn.execute("""
                UPDATE incident_tracker
                SET vendor_confirmed = 1,
                    vendor_confirmed_at = COALESCE(vendor_confirmed_at, ?),
                    status = CASE WHEN status IN ('DISPATCHED', 'PARTS_PENDING')
                                  THEN 'VENDOR_CONFIRMED' ELSE status END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE incident_id = ?
            """, (fields.get("service_date") or when, iid))
            changed.append("vendor_confirmed")
    elif kind in CONFIRMING_KINDS and inc["status"] not in ("PENDING_CLOSEOUT", "CLOSED"):
        changed.append("evidence only")

    label = {"service_report": "Service report", "completion": "Completion",
             "invoice": "Invoice", "payment_confirmation": "Payment confirmed",
             "statement": "Statement", "scheduling": "Scheduling",
             "proposal": "Proposal", "question": "Vendor question"}.get(kind, "Vendor mail")
    detail = fields.get("summary") or msg.subject or ""
    if fields.get("invoice_number"):
        detail = f"#{fields['invoice_number']} {detail}"
    note = f"{label} {str(when)[:10]} ({msg.message_id}): {detail}"[:300]
    conn.execute("UPDATE incident_tracker SET notes = COALESCE(notes || ' | ', '') || ? "
                 "WHERE incident_id = ?", (note, iid))
    return changed


# ── AP hand-off ─────────────────────────────────────────────────────────────

def ap_label_name() -> str:
    try:
        with open(module_config_path("ap-checker", "ap-config.json"), encoding="utf-8") as f:
            return (json.load(f).get("gmail") or {}).get("source_label") or "Acme-invoice"
    except Exception:
        return "Acme-invoice"


def ap_shares_mailbox() -> bool:
    """Labelling only helps if AP intake reads the SAME mailbox."""
    try:
        from core.google_delegation import mailbox_for_purpose
        return mailbox_for_purpose("ap").lower() == mailbox_for_purpose("om").lower()
    except Exception:
        return True


def label_id(provider, name: str) -> str | None:
    for lbl in provider.list_labels() or []:
        if (lbl.get("name") or "").lower() == name.lower():
            return lbl.get("id")
    created = provider.create_label(name) or {}
    return created.get("id")


# ── Scan ────────────────────────────────────────────────────────────────────

def _record(conn, msg_id, subject, result, notes, dry_run, incident_id=None):
    if dry_run:
        return
    conn.execute("INSERT INTO om_scan_log (source_type, source_id, subject, result, "
                 "incident_id, notes) VALUES (?, ?, ?, ?, ?, ?)",
                 (SCAN_SOURCE, msg_id, (subject or "")[:300], result, incident_id,
                  (notes or "")[:200]))
    conn.commit()


def scan(conn, provider, days: int, min_confidence: float, dry_run: bool,
         label_invoices: bool = True) -> dict:
    vendors = load_vendors(conn)
    stats = {"messages": 0, "linked": 0, "no_ticket": 0, "not_vendor": 0,
             "seen": 0, "labelled": 0, "errors": 0, "tickets": set()}
    if not vendors:
        print("  No dispatch vendors with an address — nothing to match.")
        return stats

    query = build_query(vendors)
    msgs: list = []
    page_token = None
    while True:
        page = provider.fetch_messages(
            query=query, max_results=100, page_token=page_token, hydrate=False,
            newer_than_days=days, folder_scope="anywhere")
        msgs.extend(page.messages)
        page_token = page.next_page_token
        if not page_token or len(msgs) >= MAX_SCAN_MESSAGES:
            break
    if page_token:
        print(f"  (!) more than {MAX_SCAN_MESSAGES} vendor messages in {days}d — "
              f"scanning the newest {len(msgs)}")
    print(f"  Vendor messages in last {days}d: {len(msgs)}")
    stats["messages"] = len(msgs)

    want_label = label_invoices and not dry_run

    for stub in msgs:
        msg_id = stub.message_id
        if conn.execute("SELECT 1 FROM om_scan_log WHERE source_type = ? AND source_id = ?",
                        (SCAN_SOURCE, msg_id)).fetchone():
            stats["seen"] += 1
            continue
        # The report that OPENED a ticket is the ticket, not evidence about it.
        if conn.execute("SELECT 1 FROM incident_tracker WHERE report_message_id = ?",
                        (msg_id,)).fetchone():
            _record(conn, msg_id, "", "is_report", "message opened a ticket", dry_run)
            continue

        try:
            _process_message(conn, provider, msg_id, vendors, min_confidence, dry_run,
                             want_label, stats)
        except Exception as exc:
            # Not recorded: a crash is not a verdict, and the message is
            # retried next run. The rest of the window still gets scanned.
            stats["errors"] += 1
            print(f"  (!) failed on message {msg_id}: {type(exc).__name__}: {exc}")
            try:
                conn.rollback()
            except Exception:
                pass

    if stats["seen"]:
        print(f"  {stats['seen']} message(s) already classified on an earlier run")
    if stats["errors"]:
        print(f"  (!) {stats['errors']} message(s) failed and will be retried next run")
    return stats


def _process_message(conn, provider, msg_id, vendors, min_confidence, dry_run,
                     want_label, stats) -> None:
    """Classify one message and attach it to the tickets it is evidence for."""
    msg = provider.get_message(msg_id, include_body=True)
    vendor = match_vendor(msg.from_, vendors)
    if not vendor:
        stats["not_vendor"] += 1
        _record(conn, msg_id, msg.subject, "not_vendor", msg.from_, dry_run)
        return

    body = strip_quoted(msg.body or "")
    result = classify(msg.subject or "", msg.from_ or "", body, vendor["company_name"])
    if result is None:
        return                       # retry next run
    kind = (result.get("kind") or "other").strip().lower()
    if kind not in KINDS:
        kind = "other"
    confidence = _intake().coerce_confidence(result.get("confidence"))
    msg_dt = _parse_msg_date(msg.date)
    fields = {
        "message_date": msg_dt.isoformat() if msg_dt else None,
        "service_date": _parse_date(result.get("service_date")),
        "invoice_number": (result.get("invoice_number") or "").strip()[:60],
        "amount_usd": _amount(result.get("amount_usd")),
        "summary": (result.get("summary") or "").strip(),
        "confidence": confidence,
    }

    site_id, site_name = resolve_site(conn, result.get("site_hint") or msg.subject or "")
    print(f"  [{kind:20s}] {(msg.subject or '')[:50]!r}")
    print(f"      vendor={vendor['company_name']} | site={site_name or '(unresolved)'} "
          f"| conf={confidence:.2f} | {fields['summary'][:70]}")

    if kind == "other" or confidence < min_confidence:
        _record(conn, msg_id, msg.subject, "skipped",
                f"{kind} conf={confidence:.2f}", dry_run)
        return

    # Invoices go to AP whether or not a ticket matches — the bill is real.
    if kind == "invoice" and want_label and ap_shares_mailbox():
        if "ap_label" not in stats:
            stats["ap_label"] = label_id(provider, ap_label_name())
        ap_label = stats["ap_label"]
        if ap_label:
            try:
                provider.modify_message_labels(msg_id, add_label_ids=[ap_label])
                stats["labelled"] += 1
                print(f"      -> labelled {ap_label_name()} for AP intake")
            except Exception as exc:
                print(f"      (!) could not label for AP: {exc}")

    tickets = candidate_tickets(conn, vendor, site_id, msg_dt)
    if not tickets:
        stats["no_ticket"] += 1
        _record(conn, msg_id, msg.subject, "no_ticket",
                f"{kind} {vendor['company_name']} site={site_name or '?'}", dry_run)
        print("      -> no open ticket to attach to")
        return

    ids = ", ".join(f"TKT-{t['incident_id']:05d}" for t in tickets)
    if dry_run:
        stats["linked"] += 1
        stats["tickets"].update(t["incident_id"] for t in tickets)
        print(f"      -> would attach to {ids}")
        return

    # One message must not confirm a pile of telemetry tickets it cannot tell
    # apart: with more than one, it is evidence for each and proof for none.
    allow_telemetry_confirm = sum(1 for t in tickets if is_telemetry(t)) <= 1
    for inc in tickets:
        if record_evidence(conn, inc, msg, kind, vendor, fields):
            changed = apply_effects(
                conn, inc, msg, kind, fields,
                allow_confirm=allow_telemetry_confirm or not is_telemetry(inc))
            stats["tickets"].add(inc["incident_id"])
            suffix = f" ({', '.join(changed)})" if changed else ""
            print(f"      -> TKT-{inc['incident_id']:05d}{suffix}")
    conn.commit()
    stats["linked"] += 1
    _record(conn, msg_id, msg.subject, "linked", f"{kind} -> {ids}", dry_run,
            incident_id=tickets[0]["incident_id"])



def main():
    ap = argparse.ArgumentParser(description="Attach vendor correspondence to open O&M tickets")
    ap.add_argument("--dry-run", action="store_true", help="classify but write nothing")
    ap.add_argument("--days", type=int, default=7, help="scan window (default 7)")
    ap.add_argument("--min-confidence", type=float, default=0.6)
    ap.add_argument("--no-label", action="store_true",
                    help="never apply the AP intake label to invoices")
    args = ap.parse_args()

    print("=" * 60)
    print("  Vendor Correspondence -> Ticket Evidence" + ("  [DRY RUN]" if args.dry_run else ""))
    print("=" * 60)

    from core.providers.mail import get_mail_provider
    try:
        provider = get_mail_provider(purpose="om")
    except Exception as exc:
        print(f"  [X] Mail auth failed: {exc}")
        sys.exit(1)

    conn = get_connection("om")
    try:
        stats = scan(conn, provider, args.days, args.min_confidence, args.dry_run,
                     label_invoices=not args.no_label)
    finally:
        conn.close()

    verb = "would attach" if args.dry_run else "attached"
    print(f"\n  {verb} {stats['linked']} message(s) to {len(stats['tickets'])} ticket(s); "
          f"{stats['no_ticket']} with no open ticket, {stats['not_vendor']} not from a vendor, "
          f"{stats['labelled']} invoice(s) labelled for AP.")


if __name__ == "__main__":
    main()
