#!/usr/bin/env python3
"""
6-vendor-reports.py — Turn vendor-reported site issues into O&M tickets.

AlsoEnergy only sees electrons. A wasp nest, overgrown weeds, a blocked access
road or a damaged fence produce no alert and no generation signal, so they never
enter the pipeline — yet they need exactly the same lifecycle as a telemetry
incident: dispatch, quote, approval, closeout, invoice reconciliation.

This scans the O&M mailbox for vendor-initiated mail, asks Gemini whether the
message reports a NEW site issue, and if so opens an incident with
origin='vendor_email'. Routing uses work_category against
vendor_contacts.specialty, so pest work goes to the pest contractor rather than
the inverter crew.

Deliberately conservative: anything the model is unsure about is skipped rather
than turned into a ticket someone has to close by hand. Re-runs are safe — the
source message id is stored and uniquely indexed.

Usage:
  python scripts/6-vendor-reports.py --dry-run     # classify, create nothing
  python scripts/6-vendor-reports.py               # create tickets
  python scripts/6-vendor-reports.py --days 14     # widen the scan window
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)

from core.config_loader import get_config, module_config_path  # noqa: E402
from core.db_items import per_item  # noqa: E402
from core.prompts import render as render_prompt  # noqa: E402
from core.run_health import RunHealth  # noqa: E402
from core.mail_text import strip_quoted_history  # noqa: E402
from core.site_resolver import resolve_site as _core_resolve_site  # noqa: E402
from db.connection import get_connection  # noqa: E402

CONFIG = get_config()

# Site issues we can action. Values line up with vendor_contacts.specialty so the
# existing routing picks the right contractor.
# om_scan_log.source_type for this intake's classification verdicts.
SCAN_SOURCE = "vendor_report"
# Upper bound on one run's scan; the window is days, so this is a runaway guard.
MAX_SCAN_MESSAGES = 1000

WORK_CATEGORIES = {
    "Vegetation/Pest Control": ["wasp", "hornet", "bee", "weed", "vegetation",
                                "grass", "mowing", "pest", "rodent", "snake", "ants"],
    "Panel Washing":           ["soiling", "dust", "wash", "dirty panel"],
    "Site Access":             ["gate", "lock", "road", "access", "fence", "signage"],
    "Electrical/Equipment":    ["conduit", "wiring", "damage", "vandalism", "theft"],
    "O&M/Service":             [],      # fallback bucket
}

# Prompt text is tracked config (config/prompts/om_vendor_report_triage*.md).
_SYSTEM = render_prompt("om_vendor_report_triage")


def load_config():
    with open(module_config_path("om-manager", "om-config.json"), encoding="utf-8") as f:
        return json.load(f)


def _body_text(payload) -> str:
    """Flatten a Gmail payload to plain text."""
    if payload.get("body", {}).get("data"):
        try:
            return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "replace")
        except Exception:
            return ""
    for part in payload.get("parts") or []:
        if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
            try:
                return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", "replace")
            except Exception:
                continue
        nested = _body_text(part)
        if nested:
            return nested
    return ""


# One definition in core/mail_text.py (shared with 7-vendor-correspondence and
# 4-monitor-threads); the old private name is kept so callers and tests still
# find it here.
_strip_quoted = strip_quoted_history


def internal_domain() -> str:
    return (get_config("tenant") or {}).get("oauth_allowed_domain", "")


# One definition in core/site_resolver.py: a match only when it is UNIQUE; an
# ambiguous hint is (None, None) and the ticket is left for a human.
resolve_site = _core_resolve_site


def _monitoring_names(conn) -> set:
    try:
        return {(r["company_name"] or "").strip().lower() for r in conn.execute(
            "SELECT company_name FROM vendor_contacts WHERE specialty = 'Monitoring/Software'")}
    except Exception:
        return set()


def _monitoring_domains(conn) -> list:
    """Sender domains whose mail is telemetry, not a human site report."""
    domains = {"alsoenergy.com"}
    try:
        for r in conn.execute(
                "SELECT dispatch_email FROM vendor_contacts "
                "WHERE specialty = 'Monitoring/Software'"):
            addr = (r["dispatch_email"] or "")
            if "@" in addr:
                domains.add(addr.split("@")[-1].strip().lower())
    except Exception:
        pass
    return sorted(d for d in domains if d)


def find_vendor_by_specialty(conn, work_category: str, site_id):
    """Vendor for this work category AT THIS SITE, or None.

    Two rules used to live here and both were wrong.

    **The sender was preferred if their domain matched a vendor.** The person
    reporting a wasp nest is not the person you hire to remove it, so every
    pest report from Summit was dispatched straight back to Summit
    (incidents 313, 315, 321, 342, 343, 272 — all Pine Hollow, all
    Vegetation/Pest Control, all Summit). Incident 234 is the same site and
    category routed correctly to Acme Pest, which is what this looks like
    without the sender preference.

    **And an email DOMAIN is not a vendor identity.** The lookup was
    ``lower(dispatch_email) LIKE '%@<sender domain>'``. Two vendors here share
    yahoo.com and two share gmail.com, so it was a coin flip: Jordan Smith
    reports Fairhaven faults from a yahoo.com address, which matched Ridgeline's
    pinehollow.owner@yahoo.com, and three Fairhaven electrical tickets (333, 347, 350)
    were dispatched to a contractor in another state.

    The site is now scoped, ordered and required. ``site_id`` was already
    resolved one line above the old call and simply not passed, so a pest
    vendor assigned to one site could be dispatched to any other.

    Returns None rather than falling back to whoever answers: a ticket sent to
    the wrong trade is worse than one a human has to place.
    """
    if not site_id:
        return None
    return conn.execute("""
        SELECT vc.vendor_id, vc.company_name
        FROM vendor_contacts vc
        JOIN vendor_site_assignments vsa ON vc.vendor_id = vsa.vendor_id
        WHERE vsa.site_id       = ?
          AND vc.specialty      = ?
          AND vc.dispatch_email IS NOT NULL
          AND vc.dispatch_email != ''
        ORDER BY vsa.primary_vendor DESC, vc.vendor_id
        LIMIT 1
    """, (site_id, work_category)).fetchone()


def normalise_result(raw) -> dict | None:
    """The one JSON object the prompt asked for, from whatever envelope came back.

    A top-level LIST (one object, or several) is unwrapped to its first object;
    anything else is "no verdict" and the message is retried. An LLM's output
    shape is a convention, not a contract: one list-shaped answer used to kill
    the scan on the same message every day. Shared with 7-vendor-correspondence.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                return item
    return None


_CONFIDENCE_WORDS = {"high": 0.9, "medium": 0.6, "med": 0.6, "low": 0.3}


def coerce_confidence(value) -> float:
    """0..1 from a number, a numeric string, "85%", or high/medium/low; else 0.0
    (which is below every threshold, so the message is skipped, not crashed on)."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _CONFIDENCE_WORDS:
            return _CONFIDENCE_WORDS[v]
        pct = v.endswith("%")
        try:
            num = float(v.rstrip("%"))
        except ValueError:
            return 0.0
        return max(0.0, min(1.0, num / 100.0 if pct or num > 1.0 else num))
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, num / 100.0 if num > 1.0 else num))


def classify(subject: str, sender: str, body: str):
    from core.gemini_helper import call_gemini_json
    user = render_prompt("om_vendor_report_triage_user", sender=sender,
                         subject=subject, body=body[:2500])
    try:
        # None (not {}) on failure: scan() records a verdict so a message is
        # classified once, and a failed call is not a verdict — it must retry.
        return normalise_result(call_gemini_json(_SYSTEM, user, retries=1))
    except Exception as exc:
        print(f"    (!) classification failed: {exc}")
        return None


def scan(conn, provider, days: int, min_confidence: float, dry_run: bool,
         health: RunHealth | None = None) -> int:
    """Scan inbound vendor mail via the mail provider (backlog W9.4).

    ``provider.fetch_messages`` returns provider-neutral ``MailMessage`` stubs;
    the Gmail thread id rides in ``stub.raw`` and the full payload (headers +
    body) is fetched with ``provider.get_full_message`` — both MailProvider
    surface calls, never the raw ``_svc``.
    """
    internal = internal_domain()
    # Exclude the monitoring provider entirely: PowerTrack notifications arrive
    # from several addresses on that domain, and those faults already enter the
    # pipeline through telemetry. Ticketing the email copy duplicates them.
    monitoring_domains = _monitoring_domains(conn)
    excludes = [d for d in monitoring_domains if d]
    if internal:
        excludes.append(internal)
    # W11.4: structured params, not Gmail-only operators — each backend
    # compiles newer_than / exclude_from / anywhere natively.
    # Every page, not the first 50. A single unpaginated read saw only the
    # newest 50 messages — exactly 50 on every run for weeks — so a report
    # older than that inside the window was never read at all: the same
    # starvation AP intake had (CLAUDE.md, AP Intake).
    msgs: list = []
    page_token = None
    while True:
        page = provider.fetch_messages(
            query="", max_results=100, page_token=page_token, hydrate=False,
            newer_than_days=days,
            exclude_from=sorted(set(excludes)),
            folder_scope="anywhere",
        )
        msgs.extend(page.messages)
        page_token = page.next_page_token
        if not page_token or len(msgs) >= MAX_SCAN_MESSAGES:
            break
    if page_token:
        print(f"  (!) more than {MAX_SCAN_MESSAGES} inbound messages in {days}d — "
              f"scanning the newest {len(msgs)}; raise MAX_SCAN_MESSAGES")
    print(f"  Inbound vendor messages in last {days}d: {len(msgs)}")
    skipped_seen = 0

    created = 0
    seen_threads: set = set()
    health = health if health is not None else RunHealth("om_vendor_reports")

    for msg in msgs:
        health_before = health.failed
        out = {"created": 0, "seen": 0}    # a swallowed failure must count as nothing
        try:
            with per_item(conn, f"msg_{msg.message_id}", health=health):
                out = _scan_message(conn, provider, msg, seen_threads, min_confidence,
                                    dry_run, health)
            if not dry_run:
                conn.commit()              # commit, then move on: per_item never commits
            created += out["created"]
            skipped_seen += out["seen"]
        except Exception as exc:           # rollback itself failed: connection unusable
            health.fail(f"{msg.message_id}: {type(exc).__name__}: {exc}")
            raise
        if health.failed > health_before:
            print(f"  (!) message {msg.message_id} failed; it will be retried next run")

    if skipped_seen:
        print(f"  {skipped_seen} message(s) already classified on an earlier run")
    if health.failed:
        print(f"  (!) {health.failed} of {health.attempted} message(s) could not be processed")
    return created


def _scan_message(conn, provider, msg, seen_threads, min_confidence, dry_run, health) -> dict:
    """One message -> at most one ticket. Runs INSIDE a savepoint: it must not
    commit (a COMMIT destroys the savepoint); the caller commits after it."""
    out = {"created": 0, "seen": 0}
    msg_id = msg.message_id
    # Already turned into a ticket on an earlier run?
    if conn.execute("SELECT 1 FROM incident_tracker WHERE report_message_id = ?",
                    (msg_id,)).fetchone():
        return out
    # One ticket per conversation: the original report and every "Re:" in the
    # thread describe the same problem, and the thread monitor already follows
    # replies once the incident carries the thread id.
    # thread_id, not raw["threadId"]: `raw` is Graph's additional_data on
    # Outlook and carries no thread id, so the dedup silently never fired
    # there and every reply in a conversation opened its own ticket.
    thread_id = msg.thread_id or (msg.raw or {}).get("threadId")
    if thread_id and conn.execute(
            "SELECT 1 FROM incident_tracker WHERE gmail_thread_id = ? "
            "AND status NOT IN ('CLOSED','RESOLVED')", (thread_id,)).fetchone():
        return out
    if thread_id and thread_id in seen_threads:
        return out

    # Already classified on an earlier run (and not turned into a ticket)?
    # Without this record every message in the window was re-sent to the
    # LLM on every run — ~2 minutes a day re-deciding the same 50 emails.
    if conn.execute("SELECT 1 FROM om_scan_log WHERE source_type = ? "
                    "AND source_id = ?", (SCAN_SOURCE, msg_id)).fetchone():
        out["seen"] = 1
        return out

    health.attempt()
    full = provider.get_message(msg_id, include_body=True)
    subject = full.subject
    sender  = full.from_
    body    = _strip_quoted(full.body)
    if not body:
        health.attempted -= 1              # nothing to judge: not an attempt
        return out

    result = classify(subject, sender, body)
    if result is None:
        # classifier failed: retry next run, and say so — a classifier outage
        # used to print "opened 0 tickets" and exit 0.
        health.fail(f"{msg_id}: classifier returned no verdict")
        return out
    if not result.get("is_site_issue"):
        _record(conn, msg_id, subject, "not_site_issue",
                str(result.get("reason") or "")[:200], dry_run)
        return out
    confidence = coerce_confidence(result.get("confidence"))
    category   = result.get("work_category") or "O&M/Service"
    if category not in WORK_CATEGORIES:
        category = "O&M/Service"
    severity   = str(result.get("severity") or "medium").lower()
    summary    = str(result.get("summary") or subject)[:120]
    site_hint  = str(result.get("site_hint") or "").strip()

    site_id, site_name = resolve_site(conn, site_hint or subject)
    vendor = find_vendor_by_specialty(conn, category, site_id)

    print(f"  [issue] {subject[:44]!r}")
    print(f"          site={site_name or '(unresolved)'} | {category} | "
          f"severity={severity} | conf={confidence:.2f}")
    if vendor:
        print(f"          vendor={vendor['company_name']} | {summary}")
    else:
        # Loud, and the ticket is still raised: the issue is real, we just
        # have no contractor of that trade at that site. It lands
        # unassigned in the O&M console for a human to place.
        print(f"          vendor=(NONE — no '{category}' vendor assigned to "
              f"{site_name or 'this site'}; ticket will be UNASSIGNED) | {summary}")

    if vendor and str(vendor.get("company_name", "")).strip().lower() in _monitoring_names(conn):
        print("          -> skipped (monitoring provider notification)")
        _record(conn, msg_id, subject, "skipped", "monitoring provider", dry_run)
        return out
    if confidence < min_confidence:
        print(f"          -> skipped (confidence below {min_confidence})")
        _record(conn, msg_id, subject, "skipped",
                f"confidence {confidence:.2f} < {min_confidence}", dry_run)
        return out
    unlocated = site_id is None
    if unlocated:
        # A confident report with no resolvable site used to be printed and
        # dropped — a real wasp nest nobody ever heard about. It opens an
        # UNASSIGNED ticket instead (site_id NULL, listed first in the daily
        # dispatch status email) for a human to place. Dedup stays by message
        # and thread; there is no (site, trade) to merge on.
        print("          -> no known site in the message: opening an UNASSIGNED ticket")
    if thread_id:
        seen_threads.add(thread_id)

    # One open ticket per (site, trade). A second email about the same wasps
    # on a NEW thread is the same job, not a new one — thread dedup alone
    # let Pine Hollow accumulate six open Vegetation/Pest tickets (#272..#343)
    # between 2026-08-03 and 09-03, each drafted and escalated separately.
    existing = None if unlocated else conn.execute("""
        SELECT incident_id FROM incident_tracker
        WHERE site_id = ? AND work_category = ?
          AND status NOT IN ('CLOSED', 'RESOLVED')
        ORDER BY incident_id LIMIT 1
    """, (site_id, category)).fetchone()
    if existing:
        iid = existing["incident_id"]
        print(f"          -> merged into open ticket TKT-{iid:05d} "
              f"(same site and trade)")
        if not dry_run:
            conn.execute("""
                UPDATE incident_tracker
                   SET notes = COALESCE(notes || ' | ', '') || ?,
                       updated_at = CURRENT_TIMESTAMP
                 WHERE incident_id = ?
            """, (f"Also reported by {sender[:60]}: {summary}"[:400], iid))
            _record(conn, msg_id, subject, "duplicate", f"merged into incident {iid}",
                    dry_run)
        return out

    if dry_run:
        out["created"] = 1
        return out

    # Non-generation work has no revenue at risk, so priority comes from
    # severity rather than the economic-dispatch calculation.
    priority = "HIGH_PRIORITY" if severity == "high" else "BATCH"
    note = f"Reported by {sender[:60]} — {str(result.get('reason', ''))[:150]}"
    if unlocated:
        note = "UNASSIGNED: no site matched the report. " + note
        site_name = site_hint[:80] or "UNASSIGNED"
    conn.execute("""
        INSERT INTO incident_tracker
            (ae_site_name, ae_inverter_name, site_id, device_type, fault_type,
             fault_details, detected_at, status, priority, origin,
             work_category, report_message_id, reported_by, vendor_id,
             gmail_thread_id, notes)
        VALUES (?, 'SITE', ?, 'Site', ?, ?, CURRENT_TIMESTAMP, 'MONITORING', ?,
                'vendor_email', ?, ?, ?, ?, ?, ?)
        ON CONFLICT (report_message_id) WHERE report_message_id IS NOT NULL DO NOTHING
    """, (site_name, site_id, category, summary, priority, category,
          msg_id, sender[:120], vendor["vendor_id"] if vendor else None,
          thread_id, note))
    out["created"] = 1
    print(f"          -> ticket opened ({priority})"
          + (" UNASSIGNED" if unlocated else ""))
    return out


def _record(conn, msg_id, subject, result, notes, dry_run):
    """Remember a classification verdict so the message is not re-classified."""
    if dry_run:
        return
    conn.execute("INSERT INTO om_scan_log (source_type, source_id, subject, "
                 "result, notes) VALUES (?, ?, ?, ?, ?)",
                 (SCAN_SOURCE, msg_id, (subject or "")[:300], result, notes))
    # No commit here: scan() runs each message in a SAVEPOINT (per_item) and a
    # COMMIT would destroy it. The caller commits after the item.


def main():
    ap = argparse.ArgumentParser(description="Create O&M tickets from vendor-reported site issues")
    ap.add_argument("--dry-run", action="store_true", help="classify but create nothing")
    ap.add_argument("--days", type=int, default=7, help="scan window (default 7)")
    ap.add_argument("--min-confidence", type=float, default=0.7)
    args = ap.parse_args()

    print("=" * 60)
    print("  Vendor-Reported Site Issues" + ("  [DRY RUN]" if args.dry_run else ""))
    print("=" * 60)

    from core.providers.mail import get_mail_provider
    try:
        provider = get_mail_provider(purpose="om")
    except Exception as exc:
        print(f"  [X] Mail auth failed: {exc}")
        sys.exit(1)

    conn = get_connection("om")
    health = RunHealth("om_vendor_reports")
    try:
        n = scan(conn, provider, args.days, args.min_confidence, args.dry_run,
                 health=health)
    finally:
        conn.close()

    verb = "would open" if args.dry_run else "opened"
    print(f"\n  {verb} {n} ticket(s) from vendor reports.")
    health.print_summary()
    sys.exit(_exit_code(health))


def _exit_code(health: RunHealth) -> int:
    """2 when every message we tried to judge failed (a classifier outage or a
    broken connection reads as "opened 0 tickets" otherwise); one poison message
    among healthy ones is reported but does not fail the run."""
    return 2 if health.all_failed else 0


if __name__ == "__main__":
    main()
