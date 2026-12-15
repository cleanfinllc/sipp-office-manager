#!/usr/bin/env python3
"""
Storage Monitor — Daily BESS asset monitoring pipeline.
Pulls telemetry, summarizes daily stats, and raises alerts.

Steps:
  1. Pull telemetry from AE/OEM APIs → bess_daily_summary
  2. Compute alerts (SOH-below-floor, low availability, thermal)
"""

import argparse
import json
import os
import logging
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

# Ensure project root on sys.path
PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from db.connection import get_connection

logger = logging.getLogger("storage_monitor")

# ── Step 1: Pull / Ingest Telemetry ──────────────────────────────────────────

def pull_telemetry(target_date: date, dry_run: bool = False, health=None):
    """
    Pull daily telemetry for all registered storage assets.

    Unknown is not zero (D5): when the provider is unreachable, raised, or
    returned nothing for the day, NO row is written — a zero row would be
    skipped by every later run ("summary already exists"), so the day could
    never be backfilled, and it would read as a real, idle battery.
    """
    if health is None:
        from core.run_health import RunHealth
        health = RunHealth("storage-monitor")
    from core.config_loader import config_path
    storage_cfg = config_path("bess.json")
    if not storage_cfg.exists():
        print("[WARN] config/storage.json not found — skipping telemetry pull")
        return []

    with open(storage_cfg) as f:
        cfg = json.load(f)

    assets = cfg.get("assets", [])
    if not assets:
        print("[INFO] No storage assets configured")
        return []

    rows = []
    for asset in assets:
        health.attempt()
        llc = asset.get("project_co", "")
        oem = asset.get("oem", "")
        with get_connection("om") as conn:
            rec = conn.execute(
                "SELECT storage_id FROM storage_registry WHERE project_co = ? LIMIT 1",
                (llc,)
            ).fetchone()

        if not rec:
            print(f"[WARN] No storage_registry entry for {llc} — skipping")
            continue

        storage_id = rec["storage_id"]

        # Check if summary already exists for target_date
        with get_connection("om") as conn:
            existing = conn.execute(
                "SELECT id FROM bess_daily_summary "
                "WHERE storage_id = ? AND report_date = ?",
                (storage_id, target_date)
            ).fetchone()

        if existing:
            print(f"[INFO] {llc}: summary already exists for {target_date}")
            continue

        # Try to get live telemetry via monitoring provider
        telemetry = _fetch_live_telemetry(storage_id, llc, target_date, oem=oem,
                                          health=health)
        if telemetry is None:
            print(f"[SKIP] {llc}: no telemetry for {target_date} — no row written "
                  "(will retry on the next run)")
            continue

        if dry_run:
            print(f"[DRY RUN] Would insert summary for {llc} on {target_date}: "
                  f"soh={telemetry.get('soh_pct')}, avail={telemetry.get('availability_pct')}")
            continue

        with get_connection("om") as conn:
            conn.execute(
                """INSERT INTO bess_daily_summary
                   (storage_id, report_date,
                    charge_kwh, discharge_kwh, round_trip_efficiency,
                    soh_pct, soc_avg_pct, soc_min_pct, soc_max_pct,
                    cycles, throughput_mwh, availability_pct, max_temp_c,
                    peak_shaved_kw, revenue_usd)
                   VALUES (?, ?,
                           ?, ?, ?,
                           ?, ?, ?, ?,
                           ?, ?, ?, ?,
                           ?, ?)
                   ON CONFLICT (storage_id, report_date) DO NOTHING""",
                (storage_id, target_date,
                 telemetry.get("charge_kwh"),
                 telemetry.get("discharge_kwh"),
                 telemetry.get("rte_pct"),
                 telemetry.get("soh_pct"),
                 telemetry.get("soc_avg_pct"),
                 telemetry.get("soc_min_pct"),
                 telemetry.get("soc_max_pct"),
                 telemetry.get("cycles", 0),
                 telemetry.get("throughput_mwh", 0),
                 telemetry.get("availability_pct"),
                 telemetry.get("max_temp_c"),
                 telemetry.get("peak_shaved_kw", 0),
                 telemetry.get("revenue_usd", 0))
            )
        rows.append({"storage_id": storage_id, "project_co": llc, "date": str(target_date)})

    print(f"[INFO] Inserted {len(rows)} daily summaries for {target_date}")
    return rows


def _fetch_live_telemetry(
    storage_id: int, llc: str, target_date: date, oem: str = "", health=None
) -> dict | None:
    """
    Fetch live telemetry from the asset's OEM monitoring provider.

    Returns the day's metrics, or ``None`` when there is nothing to record — the
    caller then writes NO row. Two kinds of ``None``:

    * not applicable (provider unconfigured, no BESS capability, no site id
      bound): the expected steady state for an asset that is not wired up yet.
      Logged at INFO; does not degrade the run.
    * bound but failed (the fetch raised, or a bound site returned no row for
      the day): recorded on ``health``, so the run exits 2.
    """
    def _fail(reason: str) -> None:
        logger.warning("%s: %s", llc, reason)
        print(f"[WARN] {llc}: {reason}")
        if health is not None:
            health.fail(f"{llc}: {reason}")

    telemetry: dict | None = None
    try:
        from core.providers.monitoring.factory import get_monitoring_provider
    except ImportError:
        logger.info("Monitoring provider factory not available — no telemetry")
        return None

    # Select the provider by the asset's declared OEM (e.g. "Tesla" -> "tesla").
    # Passing it explicitly avoids relying on a config/monitoring.json
    # default_provider, which is not part of that file's schema.
    try:
        provider = get_monitoring_provider(provider_name=oem or None)
    except ValueError as e:
        # Unconfigured / unknown OEM — expected graceful skip, not a run failure.
        logger.info(
            "No live telemetry provider for %s (oem=%s) — no telemetry: %s",
            llc, oem or "unset", e,
        )
        return None

    # Capability check, not getattr-probing: every provider now declares what
    # it serves, and an undeclared BESS raises a NAMED CapabilityError. (The
    # old getattr probe existed because a legacy get_storage_daily lookup
    # always missed and every asset silently recorded zeros while the run
    # reported success — the capability model is the structural fix.)
    from core.providers.monitoring.capabilities import Capability
    if Capability.BESS not in provider.capabilities:
        logger.info(
            "Provider '%s' declares no BESS telemetry — no telemetry",
            oem or getattr(provider, "provider_name", "unknown"),
        )
        return None
    fetch = provider.get_bess_data

    site_ref = _binding_site_ref(llc, oem) or _provider_site_ref(oem)
    if not site_ref:
        logger.info("No provider site id configured for %s (oem=%s) — "
                    "no telemetry", llc, oem or "unset")
        return None

    start = datetime.combine(target_date, dtime.min)
    end   = datetime.combine(target_date, dtime.max)
    try:
        rows = fetch(site_ref, start, end) or []
    except Exception as e:
        _fail(f"telemetry fetch raised {type(e).__name__}: {e}")
        return None

    day = str(target_date)
    match = next((r for r in rows if str(r.get("timestamp", ""))[:10] == day), None)
    if match is None and len(rows) == 1:
        match = rows[0]           # provider returned the single requested day
    if match is None:
        _fail(f"provider returned no telemetry row for {day}")
        return None

    charge    = match.get("energy_charged_kwh")
    discharge = match.get("energy_discharged_kwh")
    if charge is None and discharge is None:
        _fail(f"telemetry row for {day} carries neither charge nor discharge")
        return None
    telemetry = {
        "charge_kwh": charge,
        "discharge_kwh": discharge,
        "soc_avg_pct": match.get("soc_pct"),
        "max_temp_c": match.get("temperature_c"),
        # Populated only when the provider measures them — NULL otherwise, so
        # the SOH / availability alerts say "not measured", not "fine".
        "soh_pct": match.get("soh_pct"),
        "availability_pct": match.get("availability_pct"),
        "throughput_mwh": round(((charge or 0) + (discharge or 0)) / 1000, 4),
    }
    if charge:
        telemetry["rte_pct"] = round((discharge or 0) / charge * 100, 2)
    return telemetry


def _binding_site_ref(llc: str, oem: str) -> str:
    """Provider-side site id from the equipment map (monitoring_sources),
    the config-owned source of truth. Empty when the entity has no binding
    for this OEM or the binding carries no external id yet."""
    try:
        from core.providers.monitoring.resolver import bindings_for_entity
        for b in bindings_for_entity(llc):
            if b.provider == (oem or "").strip().lower() and b.external_site_id:
                return b.external_site_id
    except Exception as e:
        logger.info("Equipment-map lookup unavailable for %s: %s", llc, e)
    return ""


def _provider_site_ref(oem: str) -> str:
    """Env fallback for the provider-side site id (Tesla energy site,
    Enphase system) — used when the equipment map carries no external id."""
    oem_l = (oem or "").strip().lower()
    if oem_l == "tesla":
        return os.environ.get("TESLA_ENERGY_SITE_ID", "")
    if oem_l == "enphase":
        return os.environ.get("ENPHASE_SYSTEM_ID", "")
    return ""


# ── Step 2: Alerts ───────────────────────────────────────────────────────────

def check_alerts(target_date: date, dry_run: bool = False):
    """
    Check storage assets for alert conditions:
    - SOH below warranty floor (uses soh_pct, NOT rte)
    - Availability below threshold
    - Thermal limits exceeded
    """
    alerts = []

    # SOH-below-floor check — uses the real soh_pct column
    with get_connection("om") as conn:
        rows = conn.execute("""
            SELECT sr.storage_id, sr.project_co, sr.oem,
                   COALESCE(sr.warranty_soh_floor_pct, 80) AS warranty_soh_floor_pct,
                   bds.soh_pct,
                   bds.availability_pct,
                   bds.max_temp_c
            FROM storage_registry sr
            JOIN bess_daily_summary bds ON bds.storage_id = sr.storage_id
            WHERE bds.report_date = ?
              AND bds.soh_pct IS NOT NULL
              AND bds.soh_pct < COALESCE(sr.warranty_soh_floor_pct, 80)
        """, (target_date,)).fetchall()

    for row in rows:
        alerts.append({
            "storage_id": row["storage_id"],
            "project_co": row["project_co"],
            "alert_type": "soh_below_floor",
            "message": f"{row['project_co']} ({row['oem']}): SOH {row['soh_pct']:.1f}% below warranty floor {row['warranty_soh_floor_pct']:.1f}%",
            "severity": "high"
        })

    # Low availability check (< 90%)
    with get_connection("om") as conn:
        rows = conn.execute("""
            SELECT sr.storage_id, sr.project_co, sr.oem, bds.availability_pct
            FROM storage_registry sr
            JOIN bess_daily_summary bds ON bds.storage_id = sr.storage_id
            WHERE bds.report_date = ?
              AND bds.availability_pct IS NOT NULL
              AND bds.availability_pct < 90.0
        """, (target_date,)).fetchall()

    for row in rows:
        alerts.append({
            "storage_id": row["storage_id"],
            "project_co": row["project_co"],
            "alert_type": "low_availability",
            "message": f"{row['project_co']} ({row['oem']}): Availability {row['availability_pct']:.1f}% below 90% threshold",
            "severity": "medium"
        })

    # Thermal alert (> 45°C)
    with get_connection("om") as conn:
        rows = conn.execute("""
            SELECT sr.storage_id, sr.project_co, sr.oem, bds.max_temp_c
            FROM storage_registry sr
            JOIN bess_daily_summary bds ON bds.storage_id = sr.storage_id
            WHERE bds.report_date = ?
              AND bds.max_temp_c IS NOT NULL
              AND bds.max_temp_c > 45.0
        """, (target_date,)).fetchall()

    for row in rows:
        alerts.append({
            "storage_id": row["storage_id"],
            "project_co": row["project_co"],
            "alert_type": "thermal",
            "message": f"{row['project_co']} ({row['oem']}): Max temp {row['max_temp_c']:.1f}°C exceeds 45°C limit",
            "severity": "medium"
        })

    # Insert alerts as incidents — once per (asset, alert type) while one is open.
    created = 0
    if not dry_run:
        for alert in alerts:
            if insert_alert_once(alert):
                created += 1

    print(f"[INFO] Found {len(alerts)} storage alerts for {target_date} "
          f"({created} new ticket(s), {len(alerts) - created} already open or dry-run)")
    for a in alerts:
        print(f"  [{a['severity'].upper()}] {a['message']}")

    # SOH / availability come from the provider when it measures them. When the
    # day's row has them NULL those two alerts cannot fire — say so, so "no SOH
    # alert" is not read as "SOH is fine".
    with get_connection("om") as conn:
        unmeasured = conn.execute("""
            SELECT COUNT(*) AS n FROM bess_daily_summary
            WHERE report_date = ? AND (soh_pct IS NULL OR availability_pct IS NULL)
        """, (target_date,)).fetchone()
    n_unmeasured = (unmeasured["n"] if unmeasured else 0) or 0
    if n_unmeasured:
        print(f"[INFO] {n_unmeasured} summary row(s) for {target_date} have no SOH or "
              "availability measurement — those alerts are not evaluated for them")

    return alerts


STORAGE_ORIGIN = "storage_monitor"


def insert_alert_once(alert: dict) -> bool:
    """Create the incident unless an OPEN one already exists for this asset and
    alert type. Returns True when a ticket was created.

    The fault text starts with a stable ``[alert_type]`` tag because the
    message itself carries the day's readings and changes daily. ``origin`` is
    explicit: the column default is ``'alsoenergy'``, which would route a
    battery alert through the inverter pipeline as a generation fault.
    """
    asset = str(alert.get("storage_id", "unknown"))
    tag = f"[{alert['alert_type']}]"
    with get_connection("om") as conn:
        open_row = conn.execute("""
            SELECT 1 FROM incident_tracker
            WHERE origin = ? AND device_type = 'storage'
              AND ae_inverter_name = ? AND fault_type LIKE ?
              AND status NOT IN ('CLOSED')
            LIMIT 1
        """, (STORAGE_ORIGIN, asset, tag + "%")).fetchone()
        if open_row:
            return False
        priority = "HIGH_PRIORITY" if alert["severity"] == "high" else "NORMAL"
        conn.execute("""
            INSERT INTO incident_tracker
            (ae_site_name, ae_inverter_name, site_id, device_type, fault_type,
             status, priority, origin, detected_at)
            VALUES (?, ?,
                    (SELECT site_id FROM site_registry WHERE project_co = ?),
                    'storage', ?, 'MONITORING', ?, ?, NOW())
        """, (
            alert["project_co"],
            asset,
            alert["project_co"],
            f"{tag} {alert['message']}",
            priority,
            STORAGE_ORIGIN,
        ))
    return True


# ── Main ─────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Storage Monitor — Daily BESS pipeline")
    parser.add_argument("--date", help="Target date (YYYY-MM-DD), default=yesterday")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing")
    args = parser.parse_args(argv)
    # The script never configured logging, so every logger.warning here was
    # invisible and a failed fetch left no trace in the run output.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    from core.run_health import RunHealth
    health = RunHealth("storage-monitor")

    target_date = (
        datetime.strptime(args.date, "%Y-%m-%d").date()
        if args.date
        else date.today() - timedelta(days=1)
    )

    print(f"=== Storage Monitor — {target_date} ===")
    pull_telemetry(target_date, dry_run=args.dry_run, health=health)
    check_alerts(target_date, dry_run=args.dry_run)
    health.print_summary()
    print("=== Done ===")
    return health.exit_code()


if __name__ == "__main__":
    sys.exit(main())