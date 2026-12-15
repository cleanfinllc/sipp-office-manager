#!/usr/bin/env python3
"""crosscheck_feeds.py — compare the primary feed against crosscheck feeds.

For every physical site with a secondary (role 'crosscheck') feed binding,
compare the primary feed's SITE-level daily energy against the secondary's
for a report date and land disagreements in feed_discrepancy_daily — REPORT
ONLY. The primary feed's value is never changed (schema comment: "report,
never auto-repair").

Why site-level: no second feed serves per-inverter daily energy — SolarEdge's
monitoring API has no per-inverter energy endpoint and per-inverter telemetry
returns empty (verified live 2026-08-13), so primary_kwh / secondary_kwh are
site totals. AE's total sums per-inverter BinData over KNOWN readings; a day
where every inverter is unknown is None, never a fabricated zero.

Budget-aware: a budgeted secondary (SolarEdge 250/day/site) that raises
BudgetExhausted skips that site's crosscheck with a log line — it never
degrades the primary serve.

Rows are written ONLY when there is a disagreement; a previously recorded
row that is now within tolerance is deleted — the table holds TODAY'S
disagreements, not a log.

Usage:
    python scripts/crosscheck_feeds.py                     # yesterday
    python scripts/crosscheck_feeds.py --date 2026-08-12
    python scripts/crosscheck_feeds.py --backfill 7        # last 7 days
    python scripts/crosscheck_feeds.py --tolerance 15      # % threshold
    python scripts/crosscheck_feeds.py --dry-run
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.providers.monitoring.budget import BudgetExhausted  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s")
log = logging.getLogger("crosscheck_feeds")

DEFAULT_TOLERANCE_PCT = 10.0
DEFAULT_TZ = "America/Los_Angeles"


def site_feed_pairs(active_only: bool = True) -> list[tuple]:
    """[(primary_binding, secondary_binding), ...] for every site that has a
    crosscheck feed. Primary = the lowest-priority binding; secondaries are
    bindings with role 'crosscheck'."""
    from core.providers.monitoring.resolver import all_bindings
    by_site: dict[int, list] = {}
    for b in all_bindings(active_only=active_only):
        by_site.setdefault(b.physical_site_id, []).append(b)
    pairs: list[tuple] = []
    for bs in by_site.values():
        secondaries = [b for b in bs if b.role == "crosscheck"]
        if not secondaries:
            continue
        primary = min(bs, key=lambda b: b.priority)
        for sec in secondaries:
            pairs.append((primary, sec))
    return pairs


def site_day_kwh(binding, day: date, provider=None) -> tuple:
    """(site_daily_kwh, error) for one binding on one date.

    AE: sum per-inverter BinData over KNOWN readings, using the binding's
    timezone (day boundaries are tz-sensitive). Other providers:
    get_energy_production. Any failure returns (None, message) — the caller
    skips rather than fabricates a value.
    """
    if provider is None:
        try:
            from core.providers.monitoring.resolver import provider_for
            provider = provider_for(binding)
        except Exception as e:
            return None, f"driver unavailable: {e}"
    try:
        if binding.provider == "alsoenergy":
            tz = binding.timezone or DEFAULT_TZ
            per_dev = provider.get_daily_cf(
                binding.external_site_id, day, tz=tz)
            known = [v["kwh"] for v in per_dev.values()
                     if v["kwh"] is not None]
            return (round(sum(known), 3) if known else None), None
        rows = provider.get_energy_production(
            binding.external_site_id, day, day)
        if not rows:
            return None, None
        return rows[0].get("energy_kwh"), None
    except BudgetExhausted as e:
        log.info("crosscheck skipped for %s: %s", binding.site_name, e)
        return None, str(e)
    except Exception as e:
        log.warning("fetch failed for %s/%s: %s",
                    binding.site_name, binding.provider, e)
        return None, str(e)


def classify(primary_kwh, secondary_kwh,
             tolerance_pct: float = DEFAULT_TOLERANCE_PCT):
    """Pure comparison -> row dict or None (within tolerance / nothing to
    compare). delta_pct is (secondary-primary)/primary*100; None when the
    denominator is unknown or zero. Both None -> nothing to compare."""
    if primary_kwh is None and secondary_kwh is None:
        return None
    if primary_kwh is None or secondary_kwh is None:
        return {"discrepancy_class": "coverage_gap",
                "primary_kwh": primary_kwh, "secondary_kwh": secondary_kwh,
                "delta_pct": None}
    if primary_kwh == 0 and secondary_kwh == 0:
        return None
    if primary_kwh == 0:
        return {"discrepancy_class": "value_delta",
                "primary_kwh": primary_kwh, "secondary_kwh": secondary_kwh,
                "delta_pct": None}
    delta_pct = round((secondary_kwh - primary_kwh) / primary_kwh * 100, 2)
    if abs(delta_pct) <= tolerance_pct:
        return None
    return {"discrepancy_class": "value_delta",
            "primary_kwh": primary_kwh, "secondary_kwh": secondary_kwh,
            "delta_pct": delta_pct}


def _upsert_or_delete(cur, phys_site_id: int, day: date, row) -> bool:
    """Write a discrepancy row or clear a stale one. Returns True when a
    discrepancy row was written."""
    if row is None:
        cur.execute(
            "DELETE FROM feed_discrepancy_daily "
            "WHERE physical_site_id = %s AND report_date = %s",
            (phys_site_id, day))
        return False
    cur.execute(
        """
        INSERT INTO feed_discrepancy_daily
            (physical_site_id, report_date, discrepancy_class,
             primary_provider, primary_kwh,
             secondary_provider, secondary_kwh, delta_pct)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (physical_site_id, report_date) DO UPDATE SET
            discrepancy_class = EXCLUDED.discrepancy_class,
            primary_provider = EXCLUDED.primary_provider,
            primary_kwh = EXCLUDED.primary_kwh,
            secondary_provider = EXCLUDED.secondary_provider,
            secondary_kwh = EXCLUDED.secondary_kwh,
            delta_pct = EXCLUDED.delta_pct
        """,
        (phys_site_id, day, row["discrepancy_class"],
         row["primary_provider"], row["primary_kwh"],
         row["secondary_provider"], row["secondary_kwh"],
         row["delta_pct"]))
    return True


def run(day: date, dry_run: bool = False,
        tolerance_pct: float = DEFAULT_TOLERANCE_PCT) -> dict:
    stats = {"sites": 0, "discrepancies": 0, "cleared": 0, "errors": 0}
    pairs = site_feed_pairs()
    providers: set = set()
    from core.providers.monitoring.resolver import provider_for
    from db.connection import get_connection
    conn = get_connection("om_db")
    try:
        with conn.cursor() as cur:
            for primary, secondary in pairs:
                stats["sites"] += 1
                try:
                    p_prov = provider_for(primary)
                    s_prov = provider_for(secondary)
                    providers.add(p_prov)
                    providers.add(s_prov)
                except Exception as e:
                    stats["errors"] += 1
                    log.warning("driver unavailable for %s: %s",
                                primary.site_name, e)
                    continue
                p_kwh, p_err = site_day_kwh(primary, day, provider=p_prov)
                s_kwh, s_err = site_day_kwh(secondary, day, provider=s_prov)
                if p_err or s_err:
                    stats["errors"] += 1
                    continue
                row = classify(p_kwh, s_kwh, tolerance_pct)
                if row is not None:
                    row["primary_provider"] = primary.provider
                    row["secondary_provider"] = secondary.provider
                if dry_run:
                    if row is not None:
                        log.info("[DRY-RUN] %s %s: %s primary=%.2f "
                                 "secondary=%.2f", primary.site_name, day,
                                 row["discrepancy_class"], row["primary_kwh"],
                                 row["secondary_kwh"])
                        stats["discrepancies"] += 1
                    continue
                if _upsert_or_delete(cur, primary.physical_site_id, day, row):
                    stats["discrepancies"] += 1
                else:
                    stats["cleared"] += 1
            if not dry_run:
                conn.commit()
    finally:
        for p in providers:
            try:
                p.close()
            except Exception:
                pass
        conn.close()
    log.info("crosscheck %s: %d sites, %d discrepancies, %d cleared, %d errors",
             day, stats["sites"], stats["discrepancies"], stats["cleared"],
             stats["errors"])
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", help="Report date YYYY-MM-DD (default: yesterday)")
    ap.add_argument("--backfill", type=int,
                    help="Run for the last N days (excluding today)")
    ap.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE_PCT,
                    help="value_delta threshold percent (default 10)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.backfill:
        today = date.today()
        for i in range(1, args.backfill + 1):
            run(today - timedelta(days=i), dry_run=args.dry_run,
                tolerance_pct=args.tolerance)
    else:
        day = date.fromisoformat(args.date) if args.date \
            else date.today() - timedelta(days=1)
        run(day, dry_run=args.dry_run, tolerance_pct=args.tolerance)


if __name__ == "__main__":
    main()

