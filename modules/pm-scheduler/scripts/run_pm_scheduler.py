#!/usr/bin/env python3
"""C4 — PM Scheduler: generate work orders from pm_templates × site_registry.

For each template, finds sites where `applies_to` matches, checks if a WO
already exists for the current cadence window, and creates one if not.
Also surfaces overdue/upcoming WOs for the dashboard.
"""
import argparse
import sys
import json
from datetime import date, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from db.connection import get_connection


LEGACY_CATEGORY_PANEL = "Panel Washing"
LEGACY_CATEGORY_DEFAULT = "Vegetation/Pest Control"


def _work_category(wo) -> str:
    """The vendor trade a PM ticket routes to.

    ``pm_templates.work_category`` decides. Until a human sets it, fall back to
    the historical rule (a name starting "Panel Washing" is the washing trade,
    everything else the pest vendor) so routing does not change under them.
    """
    cat = (wo.get("work_category") or "").strip()
    if cat:
        return cat
    if (wo.get("pm_name") or "").startswith(LEGACY_CATEGORY_PANEL):
        return LEGACY_CATEGORY_PANEL
    return LEGACY_CATEGORY_DEFAULT


def _dedupe_work_orders(rows) -> list:
    """One entry per pm_wo_id.

    The LEFT JOIN to pm_schedule can match several schedule rows for one work
    order (a project with both a named task and a 'Panel Washing' row), which
    returned the work order twice and opened two tickets. Keep the first row,
    preferring one that names a vendor.
    """
    out: dict = {}
    for r in rows:
        key = r["pm_wo_id"]
        if key not in out or (not out[key]["assigned_to"] and r["assigned_to"]):
            out[key] = r
    return list(out.values())


def _sites_for_template(applies_to: str, sites):
    """Sites a template covers: ''/site/all/* -> every site; ``region:XX`` -> that
    region; otherwise a comma-separated ``project_co`` list. A scope that names
    nothing known (the schema also documents ``inverter`` and ``storage``) matches
    no site — the caller warns rather than scheduling nothing silently."""
    scope = (applies_to or "").strip().lower()
    if scope in ("", "site", "all", "*"):
        return sites
    if scope.startswith("region:"):
        want = scope.split(":", 1)[1].strip()
        return [s for s in sites if (s["region"] or "").strip().lower() == want]
    wanted = {p.strip().lower() for p in scope.split(",") if p.strip()}
    matched = [s for s in sites if (s["project_co"] or "").strip().lower() in wanted]
    return matched if matched else []


def raise_tickets_for_due_work(lead_days: int = 14, dry_run: bool = False) -> int:
    """Open a dispatch ticket for each work order coming due.

    pm_work_orders is only a schedule — nothing reaches the vendor until a
    ticket exists. This creates one incident per due work order and links it
    back via pm_work_orders.incident_id, so 3-dispatch emails the contractor
    named in pm_schedule.assigned_to and the reply/quote/closeout lifecycle
    applies exactly as it does for telemetry faults.
    """
    horizon = date.today() + timedelta(days=lead_days)
    raised = 0
    with get_connection("om") as conn:
        due = conn.execute("""
            SELECT w.pm_wo_id, w.due_date, t.name AS pm_name, t.checklist,
                   t.work_category,
                   s.site_id, s.project_co, sch.assigned_to
            FROM pm_work_orders w
            JOIN pm_templates  t ON t.pm_id = w.pm_id
            JOIN site_registry s ON s.site_id = w.site_id
            LEFT JOIN pm_schedule sch
                   ON sch.project_co = s.project_co
                  AND (sch.task_name = t.name
                       OR (sch.task_name = 'Panel Washing' AND t.name LIKE 'Panel Washing%%'))
            WHERE w.incident_id IS NULL
              AND w.status = 'scheduled'
              AND w.due_date <= %s
            ORDER BY w.pm_wo_id, (sch.assigned_to IS NULL)
        """, (horizon,)).fetchall()

        for wo in _dedupe_work_orders(due):
            vendor_id = None
            if wo["assigned_to"]:
                v = conn.execute(
                    "SELECT vendor_id FROM vendor_contacts WHERE company_name ILIKE %s LIMIT 1",
                    (f"%{wo['assigned_to']}%",)).fetchone()
                vendor_id = v["vendor_id"] if v else None

            checklist = wo["checklist"] or []
            if isinstance(checklist, str):
                try:
                    checklist = json.loads(checklist)
                except Exception:
                    checklist = []
            details = f"Scheduled {wo['pm_name']} due {wo['due_date']}."
            if checklist:
                details += " Scope: " + "; ".join(str(c) for c in checklist[:4])

            print(f"  → ticket for {wo['pm_name']} @ {wo['project_co']} "
                  f"(due {wo['due_date']}, vendor={wo['assigned_to'] or 'unassigned'})")
            if dry_run:
                raised += 1
                continue

            row = conn.execute("""
                INSERT INTO incident_tracker
                    (ae_site_name, ae_inverter_name, site_id, device_type, fault_type,
                     fault_details, detected_at, status, priority, origin,
                     work_category, vendor_id, notes)
                VALUES (%s, 'SITE', %s, 'Site', %s, %s, CURRENT_TIMESTAMP,
                        'MONITORING', 'BATCH', 'pm_scheduled', %s, %s, %s)
                RETURNING incident_id
            """, (wo["project_co"], wo["site_id"], wo["pm_name"], details,
                  _work_category(wo),
                  vendor_id,
                  f"Auto-raised from PM work order {wo['pm_wo_id']}")).fetchone()
            incident_id = row["incident_id"]
            conn.execute("UPDATE pm_work_orders SET incident_id = %s WHERE pm_wo_id = %s",
                         (incident_id, wo["pm_wo_id"]))
            conn.commit()
            raised += 1
    return raised


def generate_work_orders(dry_run: bool = False) -> list[dict]:
    """Generate PM work orders from templates × sites."""
    today = date.today()
    generated = []

    with get_connection("om") as conn:
        templates = conn.execute(
            "SELECT pm_id, name, applies_to, cadence_months, checklist FROM pm_templates"
        ).fetchall()

        if not templates:
            print("[pm-scheduler] No PM templates defined — nothing to generate")
            return generated

        sites = conn.execute(
            "SELECT site_id, project_co, region FROM site_registry"
        ).fetchall()

    for tpl in templates:
        pm_id = tpl["pm_id"]
        cadence = tpl["cadence_months"]
        applies_to = (tpl["applies_to"] or "site").lower()

        # applies_to scopes the template. It was read but never used, so every
        # template fanned out to every site — a Pine Hollow wasp treatment would
        # have raised work orders for Puerto Rico and Illinois too.
        #   ''/'site'/'all'  -> every site (previous behaviour)
        #   'region:CA'      -> sites in that region
        #   'A, B, C'        -> exactly those project_co values
        covered = _sites_for_template(applies_to, sites)
        if not covered:
            print(f"[pm-scheduler] WARNING: template '{tpl['name']}' (pm_id {pm_id}) has "
                  f"applies_to='{tpl['applies_to']}' which matches no site — NOTHING is "
                  "scheduled for it. Use 'all', 'region:XX' or a project_co list.")
        for site in covered:
            site_id = site["site_id"]

            # Check if a WO already exists within this cadence window
            window_start = today - timedelta(days=cadence * 30)
            with get_connection("om") as conn:
                existing = conn.execute(
                    """SELECT pm_wo_id FROM pm_work_orders
                       WHERE pm_id = %s AND site_id = %s AND due_date >= %s
                       LIMIT 1""",
                    (pm_id, site_id, window_start)
                ).fetchone()

            if existing:
                continue

            due_date = today + timedelta(days=7)  # Default 7-day lead time

            wo = {
                "pm_id": pm_id,
                "pm_name": tpl["name"],
                "site_id": site_id,
                "project_co": site["project_co"],
                "due_date": due_date,
                "status": "scheduled",
            }

            if dry_run:
                print(f"  [DRY RUN] Would create WO: {tpl['name']} for "
                      f"{site['project_co']} due {due_date}")
                generated.append(wo)
                continue

            with get_connection("om") as conn:
                conn.execute(
                    """INSERT INTO pm_work_orders (pm_id, site_id, due_date, status)
                       VALUES (%s, %s, %s, 'scheduled')""",
                    (pm_id, site_id, due_date)
                )
            generated.append(wo)

    return generated


def check_upcoming(days_ahead: int = 14) -> list[dict]:
    """Return overdue and upcoming PM work orders."""
    today = date.today()
    horizon = today + timedelta(days=days_ahead)

    with get_connection("om") as conn:
        rows = conn.execute(
            """SELECT wo.*, t.name AS task_name, s.project_co
               FROM pm_work_orders wo
               JOIN pm_templates t ON wo.pm_id = t.pm_id
               JOIN site_registry s ON wo.site_id = s.site_id
               WHERE wo.status != 'complete' AND wo.due_date <= %s
               ORDER BY wo.due_date""",
            (horizon,),
        ).fetchall()

    result = []
    for r in rows:
        d = dict(r)
        d["overdue"] = r["due_date"] < today
        result.append(d)
    return result


def main():
    parser = argparse.ArgumentParser(description="PM Scheduler (C4)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check-only", action="store_true",
                        help="Only show upcoming/overdue, don't generate")
    parser.add_argument("--lead-days", type=int, default=14,
                        help="Raise a dispatch ticket this many days before due date")
    args = parser.parse_args()

    print("=== PM Scheduler ===")

    # Always show upcoming
    upcoming = check_upcoming()
    overdue = [u for u in upcoming if u.get("overdue")]
    print(f"  Overdue: {len(overdue)}, Upcoming (14d): {len(upcoming) - len(overdue)}")

    for u in upcoming:
        flag = "⚠️ OVERDUE" if u["overdue"] else "📅 UPCOMING"
        print(f"  {flag}: {u['project_co']} — {u['task_name']} due {u['due_date']}")

    if not args.check_only:
        generated = generate_work_orders(dry_run=args.dry_run)
        if args.dry_run:
            print(f"  [DRY RUN] Would generate {len(generated)} work orders")
        else:
            print(f"  Generated {len(generated)} new work orders")

        # Work orders are only a schedule — raise tickets so the vendor is
        # actually contacted by 3-dispatch.
        raised = raise_tickets_for_due_work(lead_days=args.lead_days,
                                            dry_run=args.dry_run)
        verb = "Would raise" if args.dry_run else "Raised"
        print(f"  {verb} {raised} dispatch ticket(s) for work due "
              f"within {args.lead_days} days")

    print("=== PM Scheduler Complete ===")


if __name__ == "__main__":
    main()