#!/usr/bin/env python3
"""
D3 Meter-vs-Telemetry Integrity Watchdog — PowerTrack meter-reading fetcher.

Fetches revenue-meter kWh from AlsoEnergy PowerTrack for each site with an AE
mapping, then calls run_trueup() to compare against telemetry (performance_kpi_daily).

Variance interpretation (owner-confirmed):
  - An inverter sum typically reads 1-3% ABOVE the revenue meter (wiring/transformer
    losses are between the inverters and the meter). A STABLE small positive gap
    (logger_kwh > meter_kwh) is normal physics — what matters is CHANGE in the gap.

Secondary cross-check: PT meter kWh rolled up per LLC vs ar.ppa_invoices.kwh_usage
for the same month — expect ~0%; validates the invoice-ingestion chain end to end.

Usage:
    python fetch_meter_readings.py --year 2026 --month 5
    python fetch_meter_readings.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import structlog
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from db.connection import get_connection

logger = structlog.get_logger("meter_trueup_fetcher")


# ---------------------------------------------------------------------------
# AE access — via the monitoring provider layer
# ---------------------------------------------------------------------------
# This script used to carry its own urllib PowerTrack client (_ae_get/_ae_post,
# get_pt_sites, find_revenue_meters, fetch_meter_kwh) plus a PT_TOKEN env /
# self-mint / token-file chain and a name-normalising site matcher. All of it
# now lives behind core/providers/monitoring: the token broker owns auth (one
# shared validated token — AlsoEnergy revokes prior tokens on a new login),
# the equipment map (monitoring_sources) owns site identity by NUMERIC id so
# no name matching is needed, and AlsoEnergyDriver.get_meter_energy is the
# BinMonth-Diff fetch (same logic, one definition:
# alsoenergy_client.query_meter_month).


def _can_reach_ae() -> bool:
    """Preflight: are AE credentials available to the broker? A missing
    credential is a named SKIP for the whole run, matching the old
    no-PT_TOKEN behavior."""
    try:
        from core.providers.monitoring.token_broker import load_ae_credentials
        load_ae_credentials()
        return True
    except RuntimeError as exc:
        logger.warning("No AE credentials for meter fetch: %s", exc)
        return False


# Set by fetch_and_trueup, read by main() to decide the exit code.
#
# Every per-site meter fetch is wrapped in `except Exception: continue`, which
# is right — one unreachable site must not abort the other seven. But it means
# a total AlsoEnergy outage produced exactly the output of a quiet month:
# "0 site(s) processed" and rc=0. That is the failure class item 1 of the W13
# punch list was about — the om_weekly wrapper swallowing a sub-step's rc, an
# agent reporting success with the data missing, caught only by the reviewing
# LLM. An empty result is only good news if nothing was attempted.
LAST_RUN_STATS: dict[str, int | bool] = {
    "attempted": 0,     # AE meter fetches tried
    "failed": 0,        # of those, how many raised
    "reached_ae": False,  # credentials resolved at all
}

# Entities skipped because their meter month was partial or implausible, with
# the reason. Kept apart from LAST_RUN_STATS (whose key set is pinned).
SKIPPED_INCOMPLETE: list[str] = []


def _get_driver():
    """Seam for tests; production returns the registered AE driver."""
    from core.providers.monitoring.alsoenergy import AlsoEnergyDriver
    return AlsoEnergyDriver()


def _ae_bindings(project_co: str) -> list:
    """Active AlsoEnergy bindings (with external ids) for an entity, from
    the equipment map."""
    try:
        from core.providers.monitoring.resolver import bindings_for_entity
        return [b for b in bindings_for_entity(project_co)
                if b.provider == "alsoenergy" and b.external_site_id]
    except Exception as exc:
        logger.warning("Equipment map unavailable for %s: %s", project_co, exc)
        return []


# ---------------------------------------------------------------------------
# Logger kWh from performance_kpi_daily
# ---------------------------------------------------------------------------

def get_logger_kwh(site_id: int, year: int, month: int) -> tuple[float, int, int]:
    """Derive telemetry (logger) kWh from performance_kpi_daily for a site/month.

    Returns (total_kwh, days_with_data, days_in_month) so callers can detect
    incomplete coverage (e.g. site commissioned mid-month) and avoid false
    HIGH VAR flags.
    """
    import calendar as _cal
    days_in_month = _cal.monthrange(year, month)[1]
    try:
        with get_connection("om") as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(actual_kwh), 0) as total,
                          COUNT(DISTINCT report_date) FILTER (WHERE actual_kwh IS NOT NULL) as n_days
                   FROM performance_kpi_daily
                   WHERE site_id = %s
                     AND EXTRACT(YEAR FROM report_date) = %s
                     AND EXTRACT(MONTH FROM report_date) = %s""",
                (site_id, year, month),
            ).fetchone()
            total = float(row["total"]) if row and row["total"] else 0.0
            days_with_data = int(row["n_days"]) if row and row["n_days"] else 0
            return total, days_with_data, days_in_month
    except Exception as exc:
        logger.warning("Could not query logger_kwh for site_id=%s: %s", site_id, exc)
        return 0.0, 0, days_in_month


def max_plausible_meter_kwh(capacity_kw: float | None, days_in_month: int) -> float | None:
    """Upper bound for one entity's monthly meter kWh: nameplate x every hour.

    No array exports more than its capacity for 24 h a day, so a monthly Diff
    above this is a register reset / meter swap / unit error, not energy.
    ``None`` when the capacity is unknown (no bound can be asserted).
    """
    if not capacity_kw or capacity_kw <= 0:
        return None
    return float(capacity_kw) * 24.0 * days_in_month


# ---------------------------------------------------------------------------
# Invoice cross-check
# ---------------------------------------------------------------------------

def invoice_crosscheck(year: int, month: int, project_cos: list[str]) -> list[dict]:
    """
    Compare per-LLC meter totals (from meter_trueup) vs ar.ppa_invoices.kwh_usage.
    Returns list of {project_co, meter_kwh, invoice_kwh, diff_pct, status}.
    """
    if not project_cos:
        return []

    results = []
    try:
        with get_connection("om") as conn:
            meter_rows = conn.execute(
                """SELECT project_co, SUM(meter_kwh) as total_meter
                   FROM meter_trueup
                   WHERE period_year = %s AND period_month = %s
                   GROUP BY project_co""",
                (year, month),
            ).fetchall()
            meter_by_llc = {r["project_co"]: float(r["total_meter"]) for r in meter_rows}
    except Exception as exc:
        logger.warning("Meter cross-check query failed: %s", exc)
        return []

    try:
        with get_connection("ar") as conn:
            for llc in project_cos:
                meter_total = meter_by_llc.get(llc, 0.0)
                try:
                    row = conn.execute(
                        """SELECT COALESCE(SUM(kwh_usage), 0) as inv_kwh
                           FROM ppa_invoices
                           WHERE project_co = %s
                             AND invoice_year = %s AND invoice_month = %s""",
                        (llc, year, month),
                    ).fetchone()
                    inv_kwh = float(row["inv_kwh"]) if row else 0.0
                except Exception:
                    inv_kwh = 0.0

                if meter_total > 0 and inv_kwh > 0:
                    diff_pct = round((inv_kwh - meter_total) / meter_total * 100, 2)
                else:
                    diff_pct = None

                results.append({
                    "project_co": llc,
                    "meter_kwh": round(meter_total, 2),
                    "invoice_kwh": round(inv_kwh, 2),
                    "diff_pct": diff_pct,
                    "status": "MATCH" if diff_pct is not None and abs(diff_pct) < 2 else ("MISMATCH" if diff_pct is not None else "NO_DATA"),
                })
    except Exception as exc:
        logger.warning("Invoice cross-check AR query failed: %s", exc)

    return results


# ---------------------------------------------------------------------------
# Main fetch + trueup flow
# ---------------------------------------------------------------------------

def fetch_and_trueup(year: int, month: int, dry_run: bool = False) -> list[dict]:
    """
    For each site with an AE mapping:
      1. Find the revenue meter in PowerTrack
      2. Fetch meter kWh for the month
      3. Get logger kWh from performance_kpi_daily
      4. Call run_trueup() to write meter_trueup rows

    Returns list of result dicts.

    Also records ``LAST_RUN_STATS`` so ``main()`` can tell "nothing to do" from
    "everything failed" — see that dict's own comment.
    """
    LAST_RUN_STATS.update(attempted=0, failed=0, reached_ae=False)
    SKIPPED_INCOMPLETE.clear()
    if not _can_reach_ae():
        print("SKIPPED: No AlsoEnergy credentials available")
        return []
    LAST_RUN_STATS["reached_ae"] = True
    driver = _get_driver()
    try:

        # Get site_registry sites with AE mappings
        with get_connection("om") as conn:
            sites = conn.execute(
                """SELECT sr.site_id, sr.project_co,
                          SUM(ir.rated_kw) AS capacity_kw
                   FROM site_registry sr
                   JOIN inverter_registry ir ON sr.site_id = ir.site_id
                   WHERE ir.ae_site_name IS NOT NULL
                   GROUP BY sr.site_id, sr.project_co
                   ORDER BY sr.site_id"""
            ).fetchall()

            # Also get all ae_site_name → site_id mappings
            ae_mappings = conn.execute(
                """SELECT ae_site_name, site_id FROM inverter_registry
                   WHERE ae_site_name IS NOT NULL"""
            ).fetchall()

        # Group ae_site_names by site_id
        ae_by_site: dict[int, list[str]] = {}
        for m in ae_mappings:
            ae_by_site.setdefault(m["site_id"], []).append(m["ae_site_name"])

        # Check for offset entities (revenue_model)
        from core.config_loader import config_path
        entities_path = config_path("entities.json")
        offset_llcs: set[str] = set()
        try:
            ent_cfg = json.loads(entities_path.read_text(encoding="utf-8"))
            for ent in ent_cfg.get("entities", []):
                if ent.get("revenue_model") == "offset":
                    offset_llcs.add(ent.get("legal_name", ""))
        except Exception:
            pass  # No entities with offset model yet

        results = []
        processed_llcs: set[str] = set()

        for site_row in sites:
            site_id = site_row["site_id"]
            project_co = site_row["project_co"]
            ae_names = ae_by_site.get(site_id, [])
            processed_llcs.add(project_co)

            if not ae_names:
                print(f"  SKIPPED {project_co} (no AE site mapping)")
                logger.info("SKIPPED %s — no AE site mapping", project_co)
                continue

            # Sum meter kWh across the entity's AE physical sites, addressed by
            # NUMERIC id from the equipment map — no name matching (the en-dash
            # class of bug), no per-inverter duplication (Civic Annex was once
            # fetched 11x from inverter_registry name rows).
            # tz deliberately stays America/Los_Angeles for parity with the
            # pre-migration behavior, which used it for ALL sites including
            # CDT/PR; switching to per-site tz shifts month boundaries and is an
            # owner decision, not a migration side effect.
            total_meter_kwh = 0.0
            meter_found = False
            # Why this entity's meter total cannot be trusted as the FULL month.
            # A fetch that failed, a meter that served nothing, or an
            # implausible reading each make the sum a lower bound; storing it
            # as the month's meter kWh would book a comms failure as a
            # variance against the logger.
            incomplete: list[str] = []

            bindings = _ae_bindings(project_co)
            if not bindings:
                logger.info("SKIPPED %s — no AlsoEnergy bindings in equipment map",
                            project_co)
            seen_ext: set = set()
            for b in bindings:
                if b.external_site_id in seen_ext:
                    continue
                seen_ext.add(b.external_site_id)
                LAST_RUN_STATS["attempted"] += 1
                try:
                    meter_rows = driver.get_meter_energy(
                        b.external_site_id, year, month)
                except Exception as exc:
                    LAST_RUN_STATS["failed"] += 1
                    incomplete.append(f"fetch for '{b.site_name}' failed ({exc})")
                    logger.warning("Meter fetch failed for %s (%s): %s",
                                   b.site_name, b.external_site_id, exc)
                    continue
                if not meter_rows:
                    logger.info("SKIPPED AE site '%s' — no revenue meter device found",
                                b.site_name)
                    continue
                for mr in meter_rows:
                    if mr["kwh"] is not None:
                        total_meter_kwh += mr["kwh"]
                        meter_found = True
                        logger.info("AE site '%s' [%s]: meter kWh = %.2f",
                                    b.site_name, mr["meter_name"][:30], mr["kwh"])
                    else:
                        incomplete.append(
                            f"meter '{mr['meter_name'][:30]}' at '{b.site_name}' "
                            f"served no kWh")
                        logger.info("AE site '%s' [%s]: no meter kWh data",
                                    b.site_name, mr["meter_name"][:30])

            if incomplete:
                print(f"  SKIPPED {project_co}: meter month is INCOMPLETE — "
                      f"{'; '.join(incomplete)} (nothing written)")
                logger.warning("SKIPPED %s — partial meter fetch: %s",
                               project_co, "; ".join(incomplete))
                SKIPPED_INCOMPLETE.append(project_co)
                continue

            if not meter_found or total_meter_kwh == 0:
                print(f"  SKIPPED {project_co} (no meter device or no data)")
                logger.info("SKIPPED %s — no meter device or no data", project_co)
                continue

            import calendar as _cal
            bound = max_plausible_meter_kwh(
                site_row.get("capacity_kw") if hasattr(site_row, "get") else None,
                _cal.monthrange(year, month)[1])
            if bound is not None and total_meter_kwh > bound:
                print(f"  SKIPPED {project_co}: meter {total_meter_kwh:,.0f} kWh exceeds "
                      f"the physical maximum {bound:,.0f} kWh for the registered "
                      f"capacity (register reset / meter swap?) — nothing written")
                logger.warning("SKIPPED %s — implausible meter kWh %.0f > %.0f",
                               project_co, total_meter_kwh, bound)
                SKIPPED_INCOMPLETE.append(project_co)
                continue

            # Get logger kWh from performance_kpi_daily (now returns coverage info)
            logger_kwh, days_with_data, days_in_month = get_logger_kwh(site_id, year, month)
            coverage_pct = round(days_with_data / days_in_month * 100) if days_in_month > 0 else 0
            # Partial = ANY missing day. The meter month is whole by
            # construction; a logger month missing even its last day (the KPI
            # job writes yesterday at 07:20, this runs earlier on the 1st) is
            # ~3% short, which is inside the 5% HIGH VAR band either way.
            is_incomplete = 0 < days_with_data < days_in_month

            if days_with_data > 0 and is_incomplete:
                print(f"  ⚠️ PARTIAL DATA {project_co}: logger has {days_with_data}/{days_in_month} days "
                      f"({coverage_pct}% coverage) — variance flags may be misleading")
                logger.warning("Incomplete logger data for %s: %d/%d days (%d%%)",
                               project_co, days_with_data, days_in_month, coverage_pct)

            # Call run_trueup — modules/meter-trueup has a hyphen, so a dotted
            # import is impossible; load via sys.path like the tests do
            _scripts_dir = str(Path(__file__).resolve().parent)
            if _scripts_dir not in sys.path:
                sys.path.insert(0, _scripts_dir)
            from run_meter_trueup import run_trueup
            trueup_results = run_trueup(
                site_id=site_id,
                period_year=year,
                period_month=month,
                logger_kwh=logger_kwh if logger_kwh > 0 else None,
                meter_kwh=total_meter_kwh,
                dry_run=dry_run,
                logger_days=days_with_data,
                days_in_month=days_in_month,
            )

            for r in trueup_results:
                var_pct = r.get("variance_pct")
                if days_with_data == 0:
                    flag = "⚠️ NO LOGGER DATA"
                elif is_incomplete:
                    flag = f"⚠️ PARTIAL ({days_with_data}/{days_in_month}d)"
                elif var_pct is not None and abs(var_pct) > 5:
                    flag = "⚠️ HIGH VAR"
                else:
                    flag = "✅ OK"
                print(f"  {flag} {r['project_co']}: logger={r['logger_kwh']:.0f} "
                      f"meter={r['meter_kwh']:.0f} "
                      f"var={'n/a' if var_pct is None else f'{var_pct:.1f}%'}"
                      + (f" [logger coverage: {coverage_pct}%]" if is_incomplete else ""))
                results.append(r)

        # Invoice cross-check (skip offset entities)
        ppa_llcs = [llc for llc in processed_llcs if llc not in offset_llcs]
        if ppa_llcs and not dry_run:
            print("\n--- Invoice Cross-Check ---")
            crosscheck = invoice_crosscheck(year, month, ppa_llcs)
            for cc in crosscheck:
                if cc["diff_pct"] is not None:
                    # Add context: meter totals from partial data may explain mismatches
                    extra = ""
                    llc_results = [r for r in results if r.get("project_co") == cc["project_co"]]
                    if llc_results and "PARTIAL" in str(llc_results[0].get("variance_pct", "")):
                        extra = " ⚠️ logger data was partial"
                    print(f"  {cc['status']:8s} {cc['project_co']}: "
                          f"meter={cc['meter_kwh']:.0f} invoice={cc['invoice_kwh']:.0f} "
                          f"diff={cc['diff_pct']:.1f}%{extra}")
                else:
                    print(f"  NO_DATA  {cc['project_co']}: meter={cc['meter_kwh']:.0f} invoice={cc['invoice_kwh']:.0f}")

        # Report sites without AE mapping
        with get_connection("om") as conn:
            all_sites = conn.execute(
                "SELECT site_id, project_co FROM site_registry ORDER BY site_id"
            ).fetchall()
        for s in all_sites:
            if s["site_id"] not in ae_by_site:
                print(f"  SKIPPED {s['project_co']} (no AE mapping / non-AE provider)")
                logger.info("SKIPPED %s — no AE mapping", s["project_co"])

    finally:
        # Close the driver persistent aiohttp session (AlsoEnergyDriver.close).
        # Without this, meter_trueup exits with "Unclosed client session /
        # Unclosed connector" (found live 2026-08-17, loop-2 finding F-3).
        driver.close()
    return results


def main():
    parser = argparse.ArgumentParser(
        description="D3 Meter-vs-Telemetry Integrity Watchdog — fetch meter readings from PowerTrack"
    )
    parser.add_argument("--year", type=int, default=None, help="Period year (default: last month)")
    parser.add_argument("--month", type=int, default=None, help="Period month (default: last month)")
    parser.add_argument("--dry-run", action="store_true", help="Compute but do not write to DB")
    args = parser.parse_args()

    # Default to last month
    today = date.today()
    if args.year is None or args.month is None:
        if today.month == 1:
            year, month = today.year - 1, 12
        else:
            year, month = today.year, today.month - 1
    else:
        year, month = args.year, args.month

    print(f"=== D3 Meter-vs-Telemetry Integrity Watchdog — {year}-{month:02d} ===")
    logger.info("Starting meter trueup fetch for %d-%02d", year, month)

    from core.finance.period import period_ready
    if not period_ready(year, month):
        print(f"NOTICE: {year}-{month:02d} is not ready — the KPI job has not yet "
              f"written the month's last day, so every logger month will read "
              f"PARTIAL and variance will be NULL. Re-run on or after the 2nd.")

    results = fetch_and_trueup(year, month, dry_run=args.dry_run)

    print(f"\n{'[DRY RUN] ' if args.dry_run else ''}{len(results)} site(s) processed")

    # Exit-code convention (printed here because the reviewing LLM sees only
    # this stdout — same reason infra_check prints its own convention):
    #   0 — sites processed, or nothing to attempt (no AE mappings / no creds)
    #   2 — meter fetches were attempted and EVERY one failed
    # Without this, a total AlsoEnergy outage is indistinguishable from a
    # quiet month: 0 sites processed, rc=0, report shipped with no data.
    attempted = LAST_RUN_STATS["attempted"]
    failed = LAST_RUN_STATS["failed"]
    if attempted and failed == attempted:
        print(f"\nFAILED: all {attempted} AlsoEnergy meter fetch(es) failed — "
              f"no meter data was retrieved. Exit code 2 (0 would be "
              f"indistinguishable from a month with no sites to process).")
        print("=== Meter True-Up Fetch Complete ===")
        sys.exit(2)
    if SKIPPED_INCOMPLETE:
        print(f"WARNING: {len(SKIPPED_INCOMPLETE)} entity(ies) skipped — their "
              f"meter month was incomplete or implausible (named above). Nothing "
              f"was written for them.")
    if failed:
        print(f"WARNING: {failed} of {attempted} meter fetch(es) failed — "
              f"partial data. Exit code 0 (some sites succeeded).")
    print("=== Meter True-Up Fetch Complete ===")


if __name__ == "__main__":
    main()