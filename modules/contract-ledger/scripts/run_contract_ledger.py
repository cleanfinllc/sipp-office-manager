#!/usr/bin/env python3
"""G1 — Contract Ledger Runner: sync contracts, check key dates, alert.

A key date is ``{"label", "date", "reminder_days"?, "completed"?: true}`` inside
``contracts.key_dates``. Rules (the entity-calendar rule):

* **Upcoming** — inside its reminder window (``reminder_days`` before the date,
  default 30). Mailed on the day the window opens and at 14/7/3/1/0 days, so a
  daily agent is not a daily nag.
* **Overdue** — the date has passed and the item is not marked complete. It
  alerts on EVERY run until a human sets ``"completed": true`` (or
  ``"completed_at": "<date>"``) on that key date. The old filter
  ``today <= date`` made a missed renewal vanish the morning after it was due.
* Alerts go to the admin address through the mail provider. A send that cannot
  happen exits 2 (never "Done" with exit 0).
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from datetime import date, timedelta

from db.connection import get_connection

MILESTONE_DAYS = (14, 7, 3, 1, 0)


def _is_complete(item: dict) -> bool:
    return bool(item.get("completed") or item.get("completed_at"))


def _parse_date(raw) -> date | None:
    if isinstance(raw, date):
        return raw
    return date.fromisoformat(str(raw)[:10])


def collect_alerts(contracts, today: date, health=None) -> list[dict]:
    """Upcoming (in window) and overdue (past, not complete) key dates."""
    alerts: list[dict] = []
    for c in contracts:
        kd = c["key_dates"]
        if isinstance(kd, str):
            try:
                kd = json.loads(kd)
            except ValueError:
                if health is not None:
                    health.degraded(f"contract {c['contract_id']}: key_dates is not valid JSON")
                continue
        if not kd:
            continue
        for item in kd:
            raw = item.get("date")
            if not raw or _is_complete(item):
                continue
            try:
                d = _parse_date(raw)
                reminder_days = int(item.get("reminder_days", 30))
            except (TypeError, ValueError):
                if health is not None:
                    health.degraded(f"contract {c['contract_id']} "
                                    f"({item.get('label', 'Key Date')}): unreadable date {raw!r}")
                continue
            days_until = (d - today).days
            overdue = days_until < 0
            if not overdue and today < d - timedelta(days=reminder_days):
                continue
            alerts.append({
                "contract_id": c["contract_id"],
                "counterparty": c["counterparty"],
                "type": c["contract_type"],
                "project_co": c["project_co"],
                "label": item.get("label", "Key Date"),
                "date": str(d),
                "days_until": days_until,
                "overdue": overdue,
                "reminder_days": reminder_days,
            })
    alerts.sort(key=lambda a: a["date"])
    return alerts


def due_for_email(alerts: list[dict]) -> list[dict]:
    """Overdue always; upcoming only on the day its window opens or a milestone."""
    out = []
    for a in alerts:
        if a["overdue"] or a["days_until"] in MILESTONE_DAYS or a["days_until"] == a["reminder_days"]:
            out.append(a)
    return out


def _line(a: dict) -> str:
    who = f"{a['counterparty']} ({a['type']})"
    if a["overdue"]:
        return f"OVERDUE by {-a['days_until']}d: {who}: {a['label']} [{a['date']}]"
    return f"in {a['days_until']}d: {who}: {a['label']} [{a['date']}]"


def build_body(alerts: list[dict]) -> str:
    overdue = [a for a in alerts if a["overdue"]]
    upcoming = [a for a in alerts if not a["overdue"]]
    parts = []
    if overdue:
        parts.append(f"OVERDUE — {len(overdue)} key date(s) passed and not marked complete. "
                     "These repeat every run until \"completed\": true is set on the key date.")
        parts += [f"  {_line(a)}" for a in overdue]
    if upcoming:
        parts.append(f"UPCOMING — {len(upcoming)}")
        parts += [f"  {_line(a)}" for a in upcoming]
    return "\n".join(parts)


def send_alerts(alerts: list[dict], health) -> bool:
    """Mail the alerts to the admin address. False (and recorded) if it cannot."""
    from core.config_loader import get_config
    profile = get_config("company-profile") or {}
    to_email = profile.get("notification_email") or profile.get("admin_email") or ""
    from_email = (profile.get("gmail") or {}).get("from_email") or profile.get("admin_email") or ""
    if not to_email or not from_email:
        health.side_effect_failed("no admin/notification email in company-profile — alerts not sent")
        return False
    try:
        from core.providers.mail import get_mail_provider
        provider = get_mail_provider(purpose="om")
        n_over = sum(1 for a in alerts if a["overdue"])
        subject = (f"Contract Ledger — {n_over} OVERDUE, {len(alerts) - n_over} upcoming"
                   if n_over else f"Contract Ledger — {len(alerts)} key date(s) approaching")
        provider.send_message(to=to_email, subject=subject, body=build_body(alerts),
                              from_addr=from_email)
    except Exception as exc:
        health.side_effect_failed(f"contract alert email not sent: {type(exc).__name__}: {exc}")
        return False
    print(f"[contract-ledger] Alert email sent to {to_email} ({len(alerts)} item(s))")
    return True


def main(argv=None) -> int:
    from core.run_health import RunHealth

    argv = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in argv
    print(f"[contract-ledger] dry_run={dry_run}")
    health = RunHealth("contract-ledger")

    conn = get_connection("office_manager")
    try:
        today = date.today()
        contracts = conn.execute(
            "SELECT contract_id, counterparty, contract_type, project_co, key_dates FROM contracts"
        ).fetchall()
        alerts = collect_alerts(contracts, today, health)
    finally:
        conn.close()

    overdue = [a for a in alerts if a["overdue"]]
    print(f"[contract-ledger] Found {len(alerts) - len(overdue)} upcoming and "
          f"{len(overdue)} overdue key date(s)")
    if overdue:
        print("[contract-ledger] === OVERDUE ===")
        for a in overdue:
            print(f"  ⚠ {_line(a)}")
    for a in alerts:
        if not a["overdue"]:
            print(f"  ⚠ {_line(a)}")

    to_send = due_for_email(alerts)
    if to_send and not dry_run:
        send_alerts(to_send, health)
    elif to_send:
        print(f"[contract-ledger] DRY RUN — would email {len(to_send)} item(s)")

    health.print_summary()
    print("[contract-ledger] Done")
    return health.exit_code()


if __name__ == "__main__":
    sys.exit(main())
