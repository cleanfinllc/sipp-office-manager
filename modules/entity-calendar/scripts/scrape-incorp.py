"""
Entity Calendar — https://ems.incorp.com

Pulls every compliance calendar item straight from the InCorp EMS backend API,
stores them in entity_calendar_events (office_manager_db), and emails a reminder
for events due within 14 days.

No browser. This used to drive Playwright through the marketing site's login
form and click the "Calendar" rail nav to intercept the XHR the React app fired;
see incorp_api.py for why that was both fragile (it broke three times) and
unnecessary. The API needs one non-obvious header and nothing else.

Usage:
    python modules/entity-calendar/scripts/scrape-incorp.py
    python modules/entity-calendar/scripts/scrape-incorp.py --dry-run
    python modules/entity-calendar/scripts/scrape-incorp.py --no-email
    python modules/entity-calendar/scripts/scrape-incorp.py --debug
"""

import argparse
import hashlib
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
# incorp_api.py sits beside this file. Python puts the script's own directory on
# sys.path for a direct invocation, but not when the dashboard launches it
# through a different working directory, so be explicit.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from db.connection import get_connection

# ── Credentials ───────────────────────────────────────────────────────────────

def load_credentials() -> dict:
    raw = os.environ.get("INCORP_CREDS")
    if raw:
        return json.loads(raw)
    creds_file = REPO / "credentials" / "incorp-creds.json"
    if creds_file.exists():
        return json.loads(creds_file.read_text())
    raise RuntimeError(
        "incorp credentials not found. Set INCORP_CREDS env var or create "
        "credentials/incorp-creds.json with {username, password}."
    )

# ── Fetch ─────────────────────────────────────────────────────────────────────

# State abbreviation embedded in entity names like "Entity2 Solar, LLC [CA-DLLC]"
import re as _re
_STATE_RE = _re.compile(r'\[([A-Z]{2})-')


def fetch_calendar(creds: dict, debug: bool = False) -> list[dict]:
    """Every calendar item from the EMS API, open and completed alike.

    Completed items are fetched deliberately. Reminders key off
    ``completed_at IS NULL``, so the agent has to *see* a completion to stop
    alerting on it — fetching only open items would leave a filing that was
    completed last month looking permanently open in our table.

    ``IncorpClient.calendar_items`` reconciles its own count against the
    server's ``total`` and raises on a short read, so anything returned here is
    the complete set.
    """
    from incorp_api import IncorpClient

    client = IncorpClient()
    username = creds.get("username") or creds.get("user") or ""
    client.login(username, creds["password"])
    print(f"[entity-calendar] Authenticated (account {client.account_id}).")

    items = client.calendar_items(include_completed=True)

    if debug:
        print(f"[entity-calendar] API returned {len(items)} raw items.")
        if items:
            print(f"[entity-calendar] First item: {items[0]}")

    events = _parse_calendar_items(items)
    if len(events) != len(items):
        # Undated or untitled rows are skipped by the parser. Say so — a count
        # that shrinks between fetch and parse is otherwise invisible.
        print(f"[entity-calendar] {len(items) - len(events)} item(s) skipped "
              "(no due date or no subject).")
    open_n = sum(1 for e in events if not e["completed_at"])
    print(f"[entity-calendar] {len(events)} calendar events retrieved "
          f"({open_n} open, {len(events) - open_n} completed).")
    return events

def _parse_calendar_items(items: list) -> list[dict]:
    """Parse calendarItems from /api/calendar/page into standard event dicts."""
    events = []
    for item in items:
        if not isinstance(item, dict):
            continue

        event_title = (item.get("subject") or "").strip()
        event_date  = _parse_date(item.get("dueDate") or "")
        entity_name = (item.get("entityName") or "").strip()

        # Extract state abbreviation from entity name, e.g. "[CA-DLLC]" -> "CA"
        m = _STATE_RE.search(entity_name)
        state_val = m.group(1) if m else ""

        # Map itemTypeId to a human-readable type (1 = Compliance Event is the only type seen)
        type_map   = {1: "Compliance Event", 2: "Filing Deadline", 3: "Tax Deadline"}
        event_type = type_map.get(item.get("itemTypeId"), "Compliance Event")

        if not event_date or not event_title:
            continue

        events.append({
            "event_date":   event_date,
            "event_title":  event_title,
            "entity_name":  entity_name,
            "event_type":   event_type,
            "state":        state_val,
            "notes":        "",
            # InCorp's own item id — the stable identity. The old key hashed
            # date + title + entity, so a moved due date created a NEW row and
            # stranded the old one open forever.
            "item_id":      item.get("id"),
            # Kept raw (ISO text or None) — the DB column is TIMESTAMPTZ and
            # NULL here is the signal that the filing is still open.
            "completed_at": (item.get("dateTimeCompleted") or None),
        })

    return events

def _parse_date(raw_str) -> date | None:
    if not raw_str:
        return None
    if isinstance(raw_str, datetime):
        return raw_str.date()
    if isinstance(raw_str, date):
        return raw_str
    s = str(raw_str).strip()
    # Strip ISO time component: "2026-06-01T00:00:00" -> "2026-06-01"
    if "T" in s:
        s = s.split("T")[0]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d, %Y",
                "%b %d, %Y", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None

# ── Database ──────────────────────────────────────────────────────────────────

def make_event_id(ev: dict) -> str:
    """Stable id: the InCorp item id when the API gave one, else the legacy hash
    (date + title + entity — which changes when a due date moves)."""
    item_id = ev.get("item_id")
    if item_id not in (None, ""):
        return f"incorp:{item_id}"
    key = f"{ev['event_date']}{ev['event_title']}{ev['entity_name']}"
    return hashlib.md5(key.encode()).hexdigest()[:16]

def upsert_events(conn, events: list[dict]) -> tuple[int, int]:
    inserted = updated = 0
    for ev in events:
        event_id = make_event_id(ev)
        existing = conn.execute(
            "SELECT id FROM entity_calendar_events WHERE event_id = %s", (event_id,)
        ).fetchone()
        if existing:
            # A moved due date is news: clear reminded_at so the new date
            # reminds again. A row that was superseded and reappears is live.
            conn.execute("""
                UPDATE entity_calendar_events
                SET reminded_at = CASE WHEN event_date IS DISTINCT FROM %s
                                       THEN NULL ELSE reminded_at END,
                    event_date=%s, event_title=%s, entity_name=%s,
                    event_type=%s, state=%s, notes=%s, completed_at=%s,
                    status='active', scraped_at=NOW()
                WHERE event_id=%s
            """, (ev["event_date"], ev["event_date"], ev["event_title"],
                  ev["entity_name"], ev["event_type"], ev["state"], ev["notes"],
                  ev["completed_at"], event_id))
            updated += 1
        else:
            conn.execute("""
                INSERT INTO entity_calendar_events
                    (event_id, event_date, event_title, entity_name, event_type,
                     state, notes, completed_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (event_id, ev["event_date"], ev["event_title"], ev["entity_name"],
                  ev["event_type"], ev["state"], ev["notes"], ev["completed_at"]))
            inserted += 1
    return inserted, updated


def supersede_absent(conn, events: list[dict]) -> int:
    """Mark open rows that a COMPLETE fetch no longer contains as ``superseded``.

    A status, never a delete: the row keeps its history (``reminded_at``), and
    a superseded row leaves every reminder and dashboard query. Only call this
    after a fetch that reconciled against the server's ``total`` and returned
    something — an empty answer must never supersede the whole calendar.
    """
    present = sorted({make_event_id(ev) for ev in events})
    if not present:
        return 0
    placeholders = ",".join(["%s"] * len(present))
    cur = conn.execute(
        "UPDATE entity_calendar_events SET status = 'superseded' "
        "WHERE status = 'active' AND completed_at IS NULL "
        f"AND event_id NOT IN ({placeholders})",
        tuple(present),
    )
    return getattr(cur, "rowcount", 0) or 0

def get_upcoming_events(conn, days: int = 14) -> list[dict]:
    """Open filings that are due soon, plus every open filing already overdue.

    Two rules, and the second is the one that was missing:

    * **Upcoming** (due within ``days``) reminds once — ``reminded_at IS NULL``
      keeps the daily agent from mailing the same deadline every morning.
    * **Overdue** (due date passed, still not completed) ignores ``reminded_at``
      and keeps alerting until InCorp reports it filed. A statutory deadline
      does not stop mattering because it slipped; under the old
      ``BETWEEN CURRENT_DATE AND CURRENT_DATE + 14`` window it went silent the
      day after it was due. Two annual reports were sitting overdue and
      un-alerted when this was found.

    ``completed_at IS NULL`` gates both — a filed item never reminds.
    """
    rows = conn.execute("""
        SELECT id, event_id, event_date::text, event_title, entity_name,
               event_type, state, notes,
               (event_date < CURRENT_DATE) AS overdue
        FROM entity_calendar_events
        WHERE completed_at IS NULL
          AND status = 'active'
          AND event_date <= (CURRENT_DATE + %s::int)
          AND (event_date < CURRENT_DATE OR reminded_at IS NULL)
        ORDER BY event_date
    """, (days,)).fetchall()
    return [dict(r) for r in rows]

def mark_reminded(conn, ids: list[int]) -> None:
    if not ids:
        return
    placeholders = ",".join(["%s"] * len(ids))
    conn.execute(
        f"UPDATE entity_calendar_events SET reminded_at = NOW() WHERE id IN ({placeholders})",
        tuple(ids)
    )

# ── Gmail reminder ────────────────────────────────────────────────────────────

def load_company_profile() -> dict:
    from core.config_loader import config_path
    profile_file = config_path("company-profile.json")
    if profile_file.exists():
        return json.loads(profile_file.read_text())
    return {}

def send_reminder(events: list[dict], no_email: bool) -> bool:
    """True only when a reminder actually left (or there was nothing to send).

    ``--no-email`` returns False: nothing was sent, so nothing may be marked.
    A mail failure returns False too — the caller must not stamp ``reminded_at``.
    """
    if not events:
        print("[entity-calendar] No upcoming events needing reminders.")
        return True

    overdue  = [e for e in events if e.get("overdue")]
    upcoming = [e for e in events if not e.get("overdue")]

    if no_email:
        print(f"[entity-calendar] --no-email: would send reminder for {len(events)} event(s):")
        for ev in events:
            tag = "OVERDUE" if ev.get("overdue") else "due"
            print(f"  {ev['event_date']}  [{tag:>7}]  {ev.get('entity_name','—')}  {ev['event_title']}")
        return False

    # The old raw-Gmail availability probe (import googleapiclient, build MIME
    # by hand) is replaced by provider construction below — the MailProvider
    # imports its SDK lazily and the graceful-skip contract now lives at the
    # construction point.

    profile    = load_company_profile()
    from_email = profile.get("gmail", {}).get("from_email") or profile.get("admin_email", "")
    to_email   = profile.get("notification_email") or profile.get("admin_email", "")

    if not from_email or not to_email:
        print("[entity-calendar] from_email / notification_email not set in config/company-profile.json — NOT sent.")
        return False

    # Shared provider: honours the tenant.json backend switch (Gmail or
    # office365), instead of the old raw get_email_client(...)._svc pin (W9.4).
    from core.providers.mail import get_mail_provider
    try:
        provider = get_mail_provider(purpose="om")
    except Exception as exc:
        print(f"[entity-calendar] Mail auth failed — reminder NOT sent: {exc}")
        return False

    def _table(rows: list[dict]) -> str:
        rows_html = ""
        for ev in rows:
            days_until = (date.fromisoformat(ev["event_date"]) - date.today()).days
            if days_until < 0:
                age, style = f"{-days_until}d overdue", "color:#b91c1c;font-weight:bold"
            else:
                age = f"{days_until}d"
                style = ("color:#ef4444;font-weight:bold" if days_until <= 7
                         else "color:#f59e0b;font-weight:bold")
            rows_html += f"""<tr>
                <td style="padding:6px 12px;border-bottom:1px solid #e2e8f0">{ev['event_date']}</td>
                <td style="padding:6px 12px;border-bottom:1px solid #e2e8f0;{style}">{age}</td>
                <td style="padding:6px 12px;border-bottom:1px solid #e2e8f0">{ev.get('entity_name') or '—'}</td>
                <td style="padding:6px 12px;border-bottom:1px solid #e2e8f0">{ev.get('event_type') or '—'}</td>
                <td style="padding:6px 12px;border-bottom:1px solid #e2e8f0">{ev['event_title']}</td>
            </tr>"""
        return f"""<table style="border-collapse:collapse;width:100%;max-width:800px">
  <thead><tr style="background:#f1f5f9">
    <th style="padding:8px 12px;text-align:left">Due</th>
    <th style="padding:8px 12px;text-align:left">Age</th>
    <th style="padding:8px 12px;text-align:left">Entity</th>
    <th style="padding:8px 12px;text-align:left">Type</th>
    <th style="padding:8px 12px;text-align:left">Description</th>
  </tr></thead>
  <tbody>{rows_html}</tbody>
</table>"""

    sections = ""
    if overdue:
        sections += f"""
<h3 style="color:#b91c1c;margin-bottom:4px">Overdue — {len(overdue)} still open</h3>
<p style="margin-top:0;font-size:0.9rem;color:#64748b">
  Past their due date and not yet reported filed by InCorp. These repeat every
  run until they close.</p>
{_table(overdue)}"""
    if upcoming:
        sections += f"""
<h3 style="color:#3b82f6;margin-bottom:4px">Due within 14 days — {len(upcoming)}</h3>
{_table(upcoming)}"""

    body_html = f"""<html><body style="font-family:sans-serif;color:#1e293b">
<h2 style="color:#3b82f6">Entity Calendar Reminder</h2>
{sections}
<p style="margin-top:16px;font-size:0.85rem;color:#64748b">
  Source: <a href="https://ems.incorp.com">InCorp EMS</a>
</p>
</body></html>"""

    # Every variant is prefixed so a Gmail filter can route the whole agent to
    # one label. Prefixing only the overdue case would leave the routine
    # reminders unfiled.
    from core.email_subject import internal_subject
    if overdue and upcoming:
        subject = internal_subject(f"Entity Calendar — {len(overdue)} OVERDUE, "
                                   f"{len(upcoming)} due within 14 days")
    elif overdue:
        subject = internal_subject(
            f"Entity Calendar — {len(overdue)} filing(s) OVERDUE")
    else:
        subject = internal_subject(f"Entity Calendar Reminder — "
                                   f"{len(upcoming)} event(s) due within 14 days")

    # send_message applies internal_subject() (idempotent) and carries the HTML
    # body structurally (W9.3). subject is already prefixed above.
    try:
        provider.send_message(
            to=to_email,
            subject=subject,
            body="Entity calendar reminder — see HTML.",
            html_body=body_html,
            from_addr=from_email,
        )
    except Exception as exc:
        print(f"[entity-calendar] Reminder send failed — NOT sent: {exc}")
        return False
    print(f"[entity-calendar] Reminder sent to {to_email} for {len(events)} upcoming event(s).")
    return True

# ── Main ──────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    from core.run_health import RunHealth

    parser = argparse.ArgumentParser(
        description="Fetch the InCorp EMS entity compliance calendar")
    parser.add_argument("--dry-run",  action="store_true", help="No DB writes, no emails")
    parser.add_argument("--no-email", action="store_true", help="Write to DB but skip email draft")
    parser.add_argument("--debug",    action="store_true",
                        help="Print the raw item count and the first item as returned by the API")
    args = parser.parse_args(argv)

    health = RunHealth("entity-calendar")
    creds = load_credentials()
    print(f"[entity-calendar] Credentials loaded for: {creds.get('username', '?')}")

    events = fetch_calendar(creds, debug=args.debug)

    if not events:
        # Still fall through to the reminder query: an overdue filing already in
        # the table must keep alerting even on a day the fetch is empty.
        health.degraded("InCorp returned no calendar items — table not reconciled")
        print("[entity-calendar] No events returned from InCorp.")

    if args.dry_run:
        print(f"[entity-calendar] DRY RUN — {len(events)} events found, no DB writes.")
        open_events = [ev for ev in events if not ev["completed_at"]]
        for ev in open_events[:15]:
            print(f"  {ev['event_date']}  {ev.get('entity_name','—'):<40}  {ev['event_title']}")
        if len(open_events) > 15:
            print(f"  ... and {len(open_events) - 15} more open")
        # Mirrors get_upcoming_events: open and either overdue, or due within 14d.
        overdue  = [ev for ev in open_events
                    if (ev["event_date"] - date.today()).days < 0]
        upcoming = [ev for ev in open_events
                    if 0 <= (ev["event_date"] - date.today()).days <= 14]
        for ev in overdue:
            print(f"  OVERDUE by {(date.today() - ev['event_date']).days}d: "
                  f"{ev.get('entity_name','—')}  {ev['event_title']}")
        print(f"[entity-calendar] {len(overdue)} overdue + {len(upcoming)} due within "
              f"14 days would trigger reminders.")
        return 0

    conn = get_connection("office_manager")
    try:
        inserted, updated = upsert_events(conn, events)
        superseded = supersede_absent(conn, events)
        print(f"[entity-calendar] DB: {inserted} inserted, {updated} updated, "
              f"{superseded} superseded (no longer in InCorp).")
        # Commit before the email: a failure to send must not lose the fetch.
        conn.commit()

        upcoming = get_upcoming_events(conn, days=14)
        n_overdue = sum(1 for ev in upcoming if ev.get("overdue"))
        print(f"[entity-calendar] {len(upcoming)} event(s) need reminders "
              f"({n_overdue} overdue, {len(upcoming) - n_overdue} due within 14 days).")

        sent = send_reminder(upcoming, no_email=args.no_email)
        if upcoming and not args.no_email:
            if sent:
                mark_reminded(conn, [ev["id"] for ev in upcoming])
                conn.commit()
            else:
                health.side_effect_failed(
                    f"{len(upcoming)} reminder(s) due but no email was sent; "
                    "not marked reminded, will retry next run")
    finally:
        conn.close()

    health.print_summary()
    print("[entity-calendar] Done.")
    return health.exit_code()

if __name__ == "__main__":
    sys.exit(main())
