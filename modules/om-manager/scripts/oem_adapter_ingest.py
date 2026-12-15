"""A1 — OEM Adapter Ingestion Script.

Uses the monitoring provider factory to fetch live site/alert data from
the configured OEM (Enphase, AlsoEnergy, etc.) and persist new/updated
incidents into incident_tracker.

Graceful skip: if no credentials are configured (api_key empty, provider
not registered, or config missing), logs a clear message and exits 0 —
this is *not* a failure (R6 / scope guard).

Usage:
    python modules/om-manager/scripts/oem_adapter_ingest.py
    python modules/om-manager/scripts/oem_adapter_ingest.py --provider enphase
    python modules/om-manager/scripts/oem_adapter_ingest.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

# Ensure project root on path
ROOT = Path(__file__).resolve().parent.parent.parent.parent
sys.path.insert(0, str(ROOT))

from core.config_loader import config_path
from db.connection import get_connection

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s")
log = logging.getLogger("oem_ingestion")


def _provider_has_credentials(provider) -> bool:
    """Check if the provider has usable credentials."""
    if hasattr(provider, "_api_key") and provider._api_key:
        return True
    if hasattr(provider, "_session") and provider._session:
        return True
    return False


# _resolve_local_site and _upsert_production were removed 2026-08-12: the
# former existed only to serve the latter, which made this script a second
# writer of performance_kpi_daily. The single writer is
# scripts/populate_performance_kpi.py (its _provider_actuals leg covers
# non-AE entities via the equipment map).


def run_ingestion(provider_name: str | None = None, dry_run: bool = False) -> dict:
    """Fetch alerts from OEM provider and upsert into incident_tracker.

    Returns dict with keys: sites_checked, alerts_processed, errors.
    """
    stats = {"sites_checked": 0, "alerts_processed": 0, "errors": []}

    # ── Load provider ───────────────────────────────────────────────────
    try:
        from core.providers.monitoring.factory import get_monitoring_provider
        provider = get_monitoring_provider(provider_name=provider_name)
    except ValueError as e:
        log.info("OEM ingestion skipped: %s", e)
        return stats
    except FileNotFoundError as e:
        log.info("OEM ingestion skipped: config not found — %s", e)
        return stats
    except Exception as e:
        log.warning("OEM ingestion: provider load failed: %s", e)
        stats["errors"].append(str(e))
        return stats

    # ── Credential check ────────────────────────────────────────────────
    if not _provider_has_credentials(provider):
        log.info(
            "OEM ingestion skipped: no credentials for '%s' — this is expected in dev",
            provider.provider_name,
        )
        return stats

    log.info("Using monitoring provider: %s", provider.provider_name)

    # ── List sites ──────────────────────────────────────────────────────
    try:
        sites = provider.list_sites()
    except Exception as e:
        log.error("Failed to list sites: %s", e)
        stats["errors"].append(f"list_sites: {e}")
        return stats

    log.info("Found %d sites from %s", len(sites), provider.provider_name)

    for site in sites:
        site_id = site.get("site_id", "")
        site_name = site.get("name", site_id)
        stats["sites_checked"] += 1

        # Daily production is NOT persisted here any more.
        # performance_kpi_daily has ONE writer — scripts/
        # populate_performance_kpi.py — whose _provider_actuals leg now
        # serves non-AE entities through the equipment map + provider layer
        # (this script's direct upsert was the second writer CLAUDE.md's
        # one-writer rule forbids, and tests/unit/test_kpi_one_writer.py
        # pins the rule). This script's job is alerts → incident_tracker.

        # ── Fetch alerts ────────────────────────────────────────────────
        try:
            alerts = provider.get_active_alerts(site_id)
        except Exception as e:
            log.warning("  Failed to get alerts for %s: %s", site_name, e)
            stats["errors"].append(f"{site_name}: {e}")
            continue

        if not alerts:
            continue

        for alert in alerts:
            alert_id = alert.get("alert_id", "")
            severity = alert.get("severity", "info")
            message = alert.get("message", "")
            raised_at = alert.get("raised_at", datetime.utcnow().isoformat())
            device_id = alert.get("device_id")
            device_type = alert.get("device_type")

            stats["alerts_processed"] += 1

            if dry_run:
                log.info(
                    "  [DRY-RUN] %s | %s | %s | %s",
                    site_name, severity, alert_id, message[:60],
                )
                continue

            # ── Upsert into incident_tracker ────────────────────────────
            try:
                conn = get_connection("om")
                try:
                    cur = conn.cursor()
                    cur.execute(
                        """
                        SELECT id FROM incident_tracker
                        WHERE source_reference = %s
                        LIMIT 1
                        """,
                        (alert_id,),
                    )
                    existing = cur.fetchone()

                    if existing:
                        cur.execute(
                            """
                            UPDATE incident_tracker
                            SET updated_at = NOW(),
                                headline = %s,
                                priority = %s
                            WHERE id = %s
                            """,
                            (message[:200], severity, existing["id"]),
                        )
                    else:
                        cur.execute(
                            """
                            INSERT INTO incident_tracker
                                (source, source_reference, headline, priority,
                                 status, created_at, updated_at)
                            VALUES (%s, %s, %s, %s, 'open', NOW(), NOW())
                            """,
                            (provider.provider_name, alert_id, message[:200], severity),
                        )
                    conn.commit()
                    try:
                        cur.close()
                    except Exception:
                        pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
            except Exception as e:
                log.warning("  DB write failed for alert %s: %s", alert_id, e)
                stats["errors"].append(f"db:{alert_id}: {e}")

    log.info(
        "OEM ingestion complete: %d sites, %d alerts, %d errors",
        stats["sites_checked"],
        stats["alerts_processed"],
        len(stats["errors"]),
    )
    return stats


# ── BESS Ingestion (Tesla Powerwall) ───────────────────────────────────


def run_bess_ingestion(dry_run: bool = False) -> dict:
    """Fetch BESS daily data from Tesla Fleet API and upsert into bess_daily_summary.

    Reads entities with storage.provider='tesla' from the resolved entities
    config (config/local/ first — never the tracked template),
    looks up the corresponding storage_registry row, fetches calendar_history
    energy data, and upserts charge/discharge into bess_daily_summary.

    Graceful skip (R6): if TESLA_ACCESS_TOKEN is not set, logs and exits 0.
    """
    stats = {"bess_rows_upserted": 0, "errors": []}

    # ── Load config to find Tesla-storage entities ───────────────────
    entities_path = config_path("entities.json")
    if not entities_path.exists():
        return stats
    with open(entities_path) as f:
        entities = json.load(f).get("entities", [])

    tesla_entities = [
        e for e in entities
        if e.get("storage", {}).get("provider") == "tesla"
    ]
    if not tesla_entities:
        return stats

    # ── Load Tesla provider ──────────────────────────────────────────
    try:
        from core.providers.monitoring.tesla import TeslaProvider
        provider = TeslaProvider()
    except Exception as e:
        log.warning("BESS ingestion: Tesla provider load failed: %s", e)
        stats["errors"].append(str(e))
        return stats

    if not provider._has_credentials():
        log.info("BESS ingestion skipped: no Tesla credentials (R6 graceful skip)")
        return stats

    # ── Process each Tesla entity ────────────────────────────────────
    from datetime import datetime, timedelta

    yesterday = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
    today = datetime.utcnow().strftime("%Y-%m-%d")

    for ent in tesla_entities:
        llc = ent.get("legal_name", "")
        site_id_env = os.environ.get("TESLA_ENERGY_SITE_ID", "")
        if not site_id_env:
            continue

        # Look up storage_registry row for this LLC
        try:
            conn = get_connection("om")
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT storage_id FROM storage_registry WHERE project_co = %s LIMIT 1",
                    (llc,),
                )
                row = cur.fetchone()
                if not row:
                    log.warning("No storage_registry row for '%s'", llc)
                    continue
                storage_id = row["storage_id"]

                # Fetch BESS data from Tesla — calendar_history returns
                # granular data only for the CURRENT day in spanned queries
                # (live-verified 2026-06-12), so query each day separately
                bess_data = []
                for back in range(1, 4):  # yesterday..3 days back
                    day = (datetime.now() - timedelta(days=back)).replace(
                        hour=0, minute=0, second=0, microsecond=0)
                    bess_data.extend(provider.get_bess_data(
                        site_id=site_id_env,
                        start=day,
                        end=day + timedelta(hours=23, minutes=59),
                    ))

                for pt in bess_data:
                    ts = pt.get("timestamp", "")
                    if not ts:
                        continue
                    report_date = ts[:10]  # YYYY-MM-DD
                    charge = pt.get("energy_charged_kwh", 0) or 0
                    discharge = pt.get("energy_discharged_kwh", 0) or 0

                    if dry_run:
                        log.info("  [DRY-RUN] BESS %s %s: charge=%.3f discharge=%.3f",
                                 llc, report_date, charge, discharge)
                        continue

                    cur.execute(
                        """
                        INSERT INTO bess_daily_summary
                            (storage_id, report_date, charge_kwh, discharge_kwh)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (storage_id, report_date) DO UPDATE SET
                            charge_kwh = EXCLUDED.charge_kwh,
                            discharge_kwh = EXCLUDED.discharge_kwh
                        """,
                        (storage_id, report_date, charge, discharge),
                    )
                    stats["bess_rows_upserted"] += 1

                conn.commit()
                try:
                    cur.close()
                except Exception:
                    pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception as e:
            log.warning("BESS DB write failed for %s: %s", llc, e)
            stats["errors"].append(f"bess:{llc}: {e}")

    log.info(
        "BESS ingestion complete: %d rows upserted, %d errors",
        stats["bess_rows_upserted"],
        len(stats["errors"]),
    )
    return stats


def main():
    parser = argparse.ArgumentParser(description="OEM monitoring ingestion job")
    parser.add_argument("--provider", help="Provider name (e.g. enphase)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.provider:
        providers = [args.provider]
    else:
        # scheduled (no-arg) path: derive solar OEM providers from entities.json —
        # AlsoEnergy entities are ingested by the om_manager pipeline, not here
        import json as _json
        ents = _json.load(open(config_path("entities.json")))["entities"]
        providers = sorted({e.get("monitoring_provider") for e in ents
                            if e.get("monitoring_provider")
                            and e.get("monitoring_provider") != "alsoenergy"})
        if not providers:
            log.info("OEM solar ingestion: no non-AlsoEnergy providers configured")
    errors = []
    for p in providers:
        result = run_ingestion(provider_name=p, dry_run=args.dry_run)
        errors.extend(result.get("errors") or [])
    # BESS/storage telemetry (entities with a `storage` block, e.g. R1001 Powerwall)
    bess = run_bess_ingestion(dry_run=args.dry_run)
    if errors or bess.get("errors"):
        log.warning("Errors: solar=%s bess=%s", errors, bess.get("errors"))
        sys.exit(1)


if __name__ == "__main__":
    main()