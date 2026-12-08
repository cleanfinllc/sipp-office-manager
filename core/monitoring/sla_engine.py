#!/usr/bin/env python3
"""C1 SLA Clock Engine + C2 Dispatch Optimization.

C1: Compute response/onsite/resolution countdowns from sla_targets
    and escalate on approaching breach (task drop on O&M Console).
C2: Triage suggests closest/highest-rated qualified technician from
    technicians table (skills/certs/region).

Both degrade gracefully when DB is unavailable.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from db.connection import get_connection

logger = logging.getLogger(__name__)


# ── C1: SLA Clock Engine ───────────────────────────────────────────────
#
# ``sla_targets`` is VENDOR-keyed (db/schema_postgres.sql; the dashboard's
# /api/om/sla route reads and writes it): sla_id, vendor_id (NULL = the
# default for every vendor), contract_ref, priority ('HIGH_PRIORITY' |
# 'normal'), response_hours, arrival_hours, resolution_hours.
#
# This engine was written against a table that never existed (project_co,
# category, onsite_hours, target_id) and against incident_tracker columns that
# never existed (project_co, category). Every call raised, a blanket except
# returned [], and /api/om/sla-clocks answered an empty list on every request;
# the O&M case agent logged the traceback on every case it read (production,
# 2026-11-12). The columns below are the real ones; tests run them against a
# real database.

SLA_COLUMNS = ("sla_id", "vendor_id", "contract_ref", "priority",
               "response_hours", "arrival_hours", "resolution_hours")

#: Phase -> the sla_targets column holding its limit. "onsite" is the phase
#: name the dashboard already renders; the column is arrival_hours.
SLA_PHASES = {"response": "response_hours", "onsite": "arrival_hours",
              "resolution": "resolution_hours"}


def sla_priority(incident_priority) -> str:
    """The sla_targets priority an incident falls under."""
    return ("HIGH_PRIORITY" if str(incident_priority or "").upper() == "HIGH_PRIORITY"
            else "normal")


def sla_targets_for_vendor(conn, vendor_id=None) -> list[dict]:
    """Targets for one vendor plus the defaults (``vendor_id IS NULL``).

    Takes the caller's connection (the case file reads on its own, so a replay
    or a test sees the same database). Raises on a database error: the caller
    decides whether that is a fact on a case or a 500.
    """
    cols = ", ".join(SLA_COLUMNS)
    if vendor_id is None:
        sql = (f"SELECT {cols} FROM sla_targets "
               "ORDER BY vendor_id NULLS LAST, priority")
        params: tuple = ()
    else:
        sql = (f"SELECT {cols} FROM sla_targets WHERE vendor_id = ? OR vendor_id IS NULL "
               "ORDER BY vendor_id NULLS LAST, priority")
        params = (vendor_id,)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_sla_targets(vendor_id=None) -> list[dict]:
    """Load SLA targets for a vendor (plus defaults), or all of them."""
    conn = get_connection("om")
    try:
        return sla_targets_for_vendor(conn, vendor_id)
    except Exception as e:
        logger.warning("Failed to fetch SLA targets: %s", e)
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def pick_target(targets: list[dict], vendor_id, priority: str) -> dict | None:
    """The vendor's own target for this priority, else the default one."""
    for t in targets:
        if t.get("vendor_id") == vendor_id and vendor_id is not None \
                and t.get("priority") == priority:
            return t
    for t in targets:
        if t.get("vendor_id") is None and t.get("priority") == priority:
            return t
    return None


def _naive_utc(value):
    """A naive-UTC datetime from a datetime (aware or not) or an ISO string."""
    from datetime import timezone
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def compute_sla_clocks(incidents: list[dict] = None, *, conn=None) -> list[dict]:
    """SLA countdowns for open incidents.

    The clock starts at ``detected_at`` (when the fault was seen), falling back
    to ``created_at``. Matching: the assigned vendor's target for the incident's
    SLA priority, else the default target. Returns one dict per incident that
    has a target, with ``<phase>_status`` OK / WARNING / CRITICAL / BREACHED.
    """
    own = conn is None
    if own:
        conn = get_connection("om")
    try:
        if incidents is None:
            incidents = [dict(r) for r in conn.execute(
                "SELECT incident_id, ae_site_name, ae_inverter_name, priority, status, "
                "       vendor_id, detected_at, created_at "
                "  FROM incident_tracker "
                " WHERE status <> 'CLOSED' "
                " ORDER BY detected_at ASC").fetchall()]
        if not incidents:
            return []

        targets = sla_targets_for_vendor(conn)
        if not targets:
            logger.info("No SLA targets configured — no clocks to compute")
            return []

        now = _naive_utc(datetime.utcnow())
        results = []
        for inc in incidents:
            priority = sla_priority(inc.get("priority"))
            target = pick_target(targets, inc.get("vendor_id"), priority)
            started = _naive_utc(inc.get("detected_at") or inc.get("created_at"))
            if not target or not started:
                continue

            elapsed_h = (now - started).total_seconds() / 3600
            clock = {
                "incident_id": inc["incident_id"],
                "ae_site_name": inc.get("ae_site_name"),
                "priority": priority,
                "status": inc.get("status"),
                "vendor_id": inc.get("vendor_id"),
                "sla_id": target.get("sla_id"),
                "started_at": started.isoformat(timespec="seconds"),
                "elapsed_hours": round(elapsed_h, 1),
            }
            for phase, column in SLA_PHASES.items():
                limit = target.get(column)
                if limit is None:
                    clock[f"{phase}_limit_h"] = None
                    clock[f"{phase}_remaining_h"] = None
                    clock[f"{phase}_status"] = "N/A"
                    continue
                limit = float(limit)
                remaining = limit - elapsed_h
                clock[f"{phase}_limit_h"] = limit
                clock[f"{phase}_remaining_h"] = round(remaining, 1)
                if remaining < 0:
                    clock[f"{phase}_status"] = "BREACHED"
                elif remaining < limit * 0.2:
                    clock[f"{phase}_status"] = "CRITICAL"
                elif remaining < limit * 0.5:
                    clock[f"{phase}_status"] = "WARNING"
                else:
                    clock[f"{phase}_status"] = "OK"
            clock["breach"] = any(clock.get(f"{p}_status") == "BREACHED"
                                  for p in SLA_PHASES)
            results.append(clock)
        return results
    except Exception as e:
        logger.warning("SLA clock computation failed: %s", e)
        return []
    finally:
        if own:
            try:
                conn.close()
            except Exception:
                pass


def escalate_breaches(clocks: list[dict]) -> list[int]:
    """Escalate incidents with breached SLAs.

    Updates incident priority to HIGH_PRIORITY and returns escalated IDs.
    """
    breached = [c for c in clocks if c.get("breach")]
    if not breached:
        return []

    escalated = []
    conn = get_connection("om")
    try:
        cur = conn.cursor()
        for c in breached:
            cur.execute("""
                UPDATE incident_tracker
                   SET priority = 'HIGH_PRIORITY',
                       updated_at = NOW()
                 WHERE incident_id = %s
                   AND priority <> 'HIGH_PRIORITY'
            """, (c["incident_id"],))
            if cur.rowcount > 0:
                escalated.append(c["incident_id"])
        conn.commit()
    except Exception as e:
        logger.exception("Escalation failed: %s", e)
        try: conn.rollback()
        except Exception: pass
    finally:
        try: conn.close()
        except Exception: pass

    if escalated:
        logger.info("Escalated %d incidents with SLA breaches", len(escalated))
    return escalated


# ── C2: Dispatch Optimization ──────────────────────────────────────────

def find_best_technician(site_id: int, required_skills: list[str] = None,
                         priority: str = "") -> list[dict]:
    """Find the best qualified technician for a dispatch.

    Scores technicians by:
    1. Skills/certification match (required_skills)
    2. Geographic proximity (region match)
    3. Rating (descending)
    4. Current workload (fewer active jobs = better)

    Returns ranked list of technician dicts with scores.
    """
    conn = get_connection("om")
    try:
        cur = conn.cursor()

        # Get site info for region matching
        cur.execute("""
            SELECT site_id, ae_site_name, region, project_co
              FROM site_registry
             WHERE site_id = %s
        """, (site_id,))
        site_cols = [c[0] for c in cur.description]
        site_rows = [dict(zip(site_cols, r)) for r in cur.fetchall()]
        site = site_rows[0] if site_rows else {}
        site_region = site.get("region", "CA")

        # Get all active technicians
        cur.execute("""
            SELECT t.technician_id, t.name, t.region, t.skills,
                   t.certifications, t.rating, t.phone, t.email,
                   t.availability_status,
                   COUNT(i.incident_id) AS active_incidents
              FROM technicians t
              LEFT JOIN incident_tracker i
                ON i.assigned_technician = t.name
               AND i.status NOT IN ('CLOSED', 'RESOLVED')
             WHERE t.availability_status IN ('available', 'on-call')
             GROUP BY t.technician_id, t.name, t.region, t.skills,
                      t.certifications, t.rating, t.phone, t.email,
                      t.availability_status
             ORDER BY t.rating DESC
        """)
        cols = [c[0] for c in cur.description]
        techs = [dict(zip(cols, r)) for r in cur.fetchall()]

        if not techs:
            return []

        results = []
        for tech in techs:
            score = 0.0

            # Region match (+40 points)
            tech_region = (tech.get("region") or "").upper()
            if tech_region == site_region.upper():
                score += 40
            elif tech_region and site_region:
                # Same state (first 2 chars)
                if tech_region[:2] == site_region[:2]:
                    score += 20

            # Skills match (+30 points per matching skill)
            if required_skills:
                tech_skills = (tech.get("skills") or "").lower()
                tech_certs = (tech.get("certifications") or "").lower()
                combined = tech_skills + " " + tech_certs
                for skill in required_skills:
                    if skill.lower() in combined:
                        score += 30

            # Rating bonus (0-20 points)
            rating = tech.get("rating") or 0
            if isinstance(rating, (int, float)):
                score += min(rating * 4, 20)

            # Workload penalty (-5 per active incident)
            active = int(tech.get("active_incidents") or 0)
            score -= active * 5

            # Priority boost for high priority
            if priority.upper() == "HIGH_PRIORITY" and tech.get("availability_status") == "available":
                score += 10

            tech["dispatch_score"] = round(score, 1)
            tech["active_incidents"] = active
            results.append(tech)

        # Sort by score descending
        results.sort(key=lambda t: t["dispatch_score"], reverse=True)
        return results
    except Exception as e:
        logger.exception("Dispatch optimization failed: %s", e)
        return []
    finally:
        try: conn.close()
        except Exception: pass


def main(dry_run: bool = False) -> dict:
    """Main entry — run SLA clock check + escalation + dispatch suggestions."""
    summary = {"sla_clocks": 0, "breaches": 0, "escalated": 0}

    # Compute SLA clocks
    clocks = compute_sla_clocks()
    summary["sla_clocks"] = len(clocks)
    breached = [c for c in clocks if c.get("breach")]
    summary["breaches"] = len(breached)

    # Escalate breaches
    if breached and not dry_run:
        escalated = escalate_breaches(clocks)
        summary["escalated"] = len(escalated)
    elif dry_run:
        summary["escalated"] = 0
        logger.info("Dry run — would escalate %d breaches", len(breached))

    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    dry = "--dry-run" in sys.argv
    result = main(dry_run=dry)
    print(json.dumps(result, indent=2, default=str))