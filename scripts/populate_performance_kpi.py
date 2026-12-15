#!/usr/bin/env python3
"""A2 — Daily performance KPI populator.

Computes per-site performance metrics from cf_daily_summary and writes
to performance_kpi_daily. Designed to run after the CF daily brief
lands (typically ~6 AM). Idempotent — uses UPSERT on (site_id, report_date).

Usage:
    python scripts/populate_performance_kpi.py                # trailing 7 days ending yesterday
    python scripts/populate_performance_kpi.py --date 2026-06-01   # that day only
    python scripts/populate_performance_kpi.py --window 14         # trailing N days
    python scripts/populate_performance_kpi.py --backfill 30  # last N days
    python scripts/populate_performance_kpi.py --month 2026-05  # whole calendar month
    python scripts/populate_performance_kpi.py --prev-month    # the previous calendar month
    python scripts/populate_performance_kpi.py --dry-run
"""
from __future__ import annotations

import argparse
import calendar
import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.run_health import RunHealth
from db.connection import get_connection

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s")
log = logging.getLogger("populate_kpi")

# Default recompute window. The upsert makes a re-run free, and a day the
# daily job missed (CF feed late, container down, AlsoEnergy outage) was
# otherwise missing FOREVER in the cloud -- the --prev-month backfill existed
# only in the local scheduler. Seven days heals any outage shorter than a week.
DEFAULT_WINDOW_DAYS = 7


def _ae_norm(col: str) -> str:
    """SQL expression that normalises an ae_site_name for joining: unify dash
    variants (en/em dash → hyphen), collapse whitespace runs, trim, lowercase.

    inverter_registry and cf_daily_summary come from different imports, so a
    single en-dash vs hyphen (e.g. "City of Entity2 – Service Yard") silently
    breaks an exact-match join and drops that array's capacity from actual_kwh
    while expected_kwh still counts it — halving the site's PR. Normalising both
    sides of the join prevents that class of mismatch.
    """
    return (f"lower(btrim(regexp_replace(translate({col}, '–—', '--'), "
            f"'\\s+', ' ', 'g')))")


# ── KPI computation ────────────────────────────────────────────────────────

def _norm_name(name: str | None) -> str:
    """Python twin of :func:`_ae_norm` (dash variants, whitespace, case)."""
    import re
    t = (name or "").translate({0x2013: "-", 0x2014: "-"})
    return re.sub(r"\s+", " ", t).strip().lower()


def site_actual_and_coverage(registry: list[dict], inv_day: dict, summary: dict) -> dict:
    """Measured kWh for one site-day and how much of the site produced it.

    Unknown is not zero (D5). A site's ``actual_kwh`` used to be
    ``rated_kw x sun_hours x avg_cf`` summed over EVERY registry inverter, where
    ``avg_cf`` is a mean over only the inverters that reported -- so a silent
    inverter was credited the site average, and a site with no telemetry at all
    summed to 0 while ``expected_kwh`` still counted it, which the curtailment
    tracker then booked as lost kWh with a dollar value.

    Args:
        registry: ``[{inverter_id, name, rated_kw}]`` -- every inverter the site has.
        inv_day:  ``{inverter_id: {cf_pct, energy_kwh}}`` from ``inverter_cf_daily``
                  (cf_pct NULL = the inverter was UNKNOWN that day).
        summary:  ``{normalised ae_site_name: {avg_cf_pct, sun_hours,
                  inverter_count, inverters_reporting, energy_kwh}}`` from
                  ``cf_daily_summary``.

    Returns ``{actual_kwh, reporting_kw, registry_kw, complete}``:
    ``actual_kwh`` None when nothing reported; ``complete`` is True when
    reporting capacity covers registry capacity, False when it does not, and
    None when the data cannot say (legacy summary rows with no coverage column).
    """
    registry_kw = sum(float(r.get("rated_kw") or 0) for r in registry)
    by_name: dict[str, list[dict]] = {}
    for r in registry:
        by_name.setdefault(_norm_name(r.get("name")), []).append(r)

    have_inv_rows = any(r["inverter_id"] in inv_day for r in registry)
    if have_inv_rows:
        # Per-inverter evidence exists: an inverter absent from it, or with a
        # NULL cf_pct, is not reporting.
        actual = 0.0
        reporting_kw = 0.0
        any_reporting = False
        for r in registry:
            d = inv_day.get(r["inverter_id"])
            if not d or d.get("cf_pct") is None:
                continue
            any_reporting = True
            rated = float(r.get("rated_kw") or 0)
            reporting_kw += rated
            if d.get("energy_kwh") is not None:
                actual += float(d["energy_kwh"])
            else:
                sm = summary.get(_norm_name(r.get("name"))) or {}
                actual += rated * float(sm.get("sun_hours") or 0) * float(d["cf_pct"]) / 100.0
        return {"actual_kwh": actual if any_reporting else None,
                "reporting_kw": reporting_kw, "registry_kw": registry_kw,
                "complete": reporting_kw >= registry_kw * (1 - 1e-9)}

    # Legacy path: only the per-array daily summary exists.
    actual = 0.0
    reporting_kw = 0.0
    any_row = False
    unverifiable = False
    for name, invs in by_name.items():
        sm = summary.get(name)
        rated_sum = sum(float(i.get("rated_kw") or 0) for i in invs)
        if not sm:
            continue                       # array with no row: not reporting
        any_row = True
        n_rep = sm.get("inverters_reporting")
        if n_rep is None:
            unverifiable = True            # written before coverage was recorded
            frac = 1.0
        else:
            frac = min(1.0, float(n_rep) / max(len(invs), 1))
        reporting_kw += rated_sum * frac
        if sm.get("energy_kwh") is not None:
            actual += float(sm["energy_kwh"])
        else:
            actual += (rated_sum * frac * float(sm.get("sun_hours") or 0)
                       * float(sm.get("avg_cf_pct") or 0) / 100.0)
    complete = reporting_kw >= registry_kw * (1 - 1e-9)
    if complete and unverifiable:
        complete = None                    # looks whole, but cannot be verified
    return {"actual_kwh": actual if any_row else None,
            "reporting_kw": reporting_kw, "registry_kw": registry_kw,
            "complete": complete}


def kpi_values(actual_kwh, expected_kwh, ppa_rate, complete,
               reporting_kw=None, registry_kw=None) -> dict:
    """The derived columns, with NULL -- never 0 -- for everything unknown.

    When part of the site is silent (``complete is False``) the gap compares
    what DID report against the share of the expectation that capacity accounts
    for: ``expected x reporting_kw / registry_kw``. A partial sum against the
    whole-site expectation would book a comms outage as lost generation; a NULL
    gap (the previous rule) blinded the whole site to the curtailment screen for
    as long as one inverter stayed silent -- Lakeside SD went dark from 2026-11-04
    on one 50 kW inverter out of 425 kW. The silent capacity itself stays a
    separate "No Data" matter and is never counted as lost kWh. With no
    capacity split to prorate by, the gap stays NULL.
    """
    performance_ratio = (round(actual_kwh / expected_kwh, 4)
                         if actual_kwh is not None and expected_kwh else None)
    basis = expected_kwh
    if complete is False:
        try:
            frac = float(reporting_kw) / float(registry_kw)
        except (TypeError, ValueError, ZeroDivisionError):
            frac = None
        basis = (expected_kwh * frac
                 if expected_kwh is not None and frac and 0 < frac < 1 else None)
    gap_known = actual_kwh is not None and basis is not None
    gap_kwh = round(actual_kwh - basis, 2) if gap_known else None
    gap_usd = (round(gap_kwh * ppa_rate, 2)
               if gap_kwh is not None and ppa_rate is not None else None)
    return {"performance_ratio": performance_ratio,
            "yield_gap_kwh": gap_kwh, "yield_gap_usd": gap_usd}


def _compute_site_kpi(site_id: int, project_co: str, report_date: date) -> Optional[dict]:
    """Compute KPI row for one site on one date. Returns dict or None."""
    date_str = report_date.isoformat()
    month = report_date.month
    year = report_date.year

    conn = get_connection("om")
    try:
        cur = conn.cursor()
        try:
            # -- actual_kwh inputs: registry, per-inverter day, per-array summary --
            cur.execute(
                "SELECT inverter_id, ae_site_name, rated_kw "
                "FROM inverter_registry WHERE site_id = %s", (site_id,))
            registry = [{"inverter_id": r["inverter_id"], "name": r["ae_site_name"],
                         "rated_kw": r["rated_kw"]} for r in cur.fetchall()]

            cur.execute(
                """
                SELECT icd.inverter_id, icd.cf_pct, icd.energy_kwh
                FROM inverter_cf_daily icd
                JOIN inverter_registry ir ON ir.inverter_id = icd.inverter_id
                WHERE ir.site_id = %s AND icd.report_date = %s
                """,
                (site_id, date_str),
            )
            inv_day = {r["inverter_id"]: {"cf_pct": r["cf_pct"],
                                          "energy_kwh": r["energy_kwh"]}
                       for r in cur.fetchall()}

            cur.execute(
                f"""
                SELECT cds.ae_site_name, cds.avg_cf_pct, cds.sun_hours,
                       cds.inverter_count, cds.inverters_reporting, cds.energy_kwh
                FROM cf_daily_summary cds
                WHERE cds.report_date = %s
                  AND {_ae_norm('cds.ae_site_name')} IN (
                      SELECT {_ae_norm('ir.ae_site_name')}
                      FROM inverter_registry ir WHERE ir.site_id = %s)
                """,
                (date_str, site_id),
            )
            summary = {_norm_name(r["ae_site_name"]): dict(r) for r in cur.fetchall()}

            cov = site_actual_and_coverage(registry, inv_day, summary)
            actual_kwh = cov["actual_kwh"]

            # -- expected_kwh: weather_adjusted_baseline first, then performance_baseline --
            expected_kwh = None

            # Try weather_adjusted_baseline (monthly total -> prorate to daily)
            cur.execute(
                """
                SELECT wa_expected_kwh
                FROM weather_adjusted_baseline
                WHERE project_co = %s AND year = %s AND month = %s
                ORDER BY created_at DESC LIMIT 1
                """,
                (project_co, year, month),
            )
            row = cur.fetchone()
            if row and row["wa_expected_kwh"]:
                days_in_month = calendar.monthrange(year, month)[1]
                expected_kwh = float(row["wa_expected_kwh"]) / days_in_month

            # Fallback: performance_baseline p50 (monthly total -> prorate to daily)
            if expected_kwh is None:
                cur.execute(
                    """
                    SELECT p50_kwh
                    FROM performance_baseline
                    WHERE site_id = %s AND month = %s
                    LIMIT 1
                    """,
                    (site_id, month),
                )
                row = cur.fetchone()
                if row and row["p50_kwh"]:
                    days_in_month = calendar.monthrange(year, month)[1]
                    expected_kwh = float(row["p50_kwh"]) / days_in_month

            # No baseline = expected is UNKNOWN (NULL), not 0: a 0 turned every
            # producing site into a positive "gap" against nothing.

            # -- availability_pct: measured time-based uptime from the AlsoEnergy
            # uptime report (site_uptime_daily), averaged over the monitoring
            # sites belonging to this project company. NULL when no report covers
            # the day -- availability is not guessed.
            #
            # This previously used a capacity-weighted share of inverters whose
            # sub-array reported CF > 0 that day. That is binary per inverter-day:
            # an inverter online for one hour counts the same as one online all
            # day, so it read 100.00% for Pine Hollow, PR 1 and Crestline Harborview
            # through a July in which measured uptime was 84.9 / 91.8 / 85.7%.
            # A producing-at-all check is a liveness signal, not availability.
            cur.execute(
                """
                SELECT AVG(uptime_pct) AS uptime
                FROM site_uptime_daily
                WHERE project_co = %s AND report_date = %s
                """,
                (project_co, report_date),
            )
            row = cur.fetchone()
            availability_pct = (
                round(float(row["uptime"]), 2)
                if row and row["uptime"] is not None else None
            )

            # -- yield_gap_usd: use ppa_rate_schedule.base_rate_per_kwh --
            cur.execute(
                """
                SELECT base_rate_per_kwh
                FROM ppa_rate_schedule
                WHERE project_co = %s AND effective_date <= %s
                ORDER BY effective_date DESC LIMIT 1
                """,
                (project_co, report_date),
            )
            row = cur.fetchone()
            ppa_rate = float(row["base_rate_per_kwh"]) if row and row["base_rate_per_kwh"] else None

            derived = kpi_values(actual_kwh, expected_kwh, ppa_rate, cov["complete"],
                                 cov.get("reporting_kw"), cov.get("registry_kw"))

            return {
                "site_id": site_id,
                "report_date": report_date,
                "actual_kwh": round(actual_kwh, 2) if actual_kwh is not None else None,
                "expected_kwh": round(expected_kwh, 2) if expected_kwh is not None else None,
                "performance_ratio": derived["performance_ratio"],
                "availability_pct": availability_pct,
                "yield_gap_kwh": derived["yield_gap_kwh"],
                "yield_gap_usd": derived["yield_gap_usd"],
                "coverage_complete": cov["complete"],
            }
        finally:
            try:
                cur.close()
            except Exception:
                pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def populate_daily(report_date: date, dry_run: bool = False,
                   health: RunHealth | None = None,
                   require_sites: bool = False) -> list[dict]:
    """Populate performance_kpi_daily for all sites on *report_date*.

    ``require_sites``: the caller says this is the TARGET day, so finding no
    site with CF data is a degraded run (an upstream feed that never landed),
    not a quiet day. The result list is unchanged either way.
    """
    date_str = report_date.isoformat()
    log.info("Computing KPIs for %s", date_str)

    # Get all sites that have CF data for the date
    conn = get_connection("om")
    try:
        cur = conn.cursor()
        try:
            cur.execute(
                f"""
                SELECT DISTINCT sr.site_id, sr.project_co
                FROM cf_daily_summary cds
                JOIN inverter_registry ir
                  ON {_ae_norm('ir.ae_site_name')} = {_ae_norm('cds.ae_site_name')}
                JOIN site_registry sr ON sr.site_id = ir.site_id
                WHERE cds.report_date = %s
                """,
                (date_str,),
            )
            sites = [(r["site_id"], r["project_co"]) for r in cur.fetchall()]
        finally:
            try:
                cur.close()
            except Exception:
                pass
    finally:
        try:
            conn.close()
        except Exception:
            pass

    log.info("Found %d sites with CF data for %s", len(sites), date_str)
    results = []
    if not sites and require_sites and health is not None:
        health.degraded(
            f"no site has CF data for {date_str} -- the CF feed did not land; "
            f"no KPI rows were written for that day")

    for site_id, project_co in sites:
        kpi = _compute_site_kpi(site_id, project_co, report_date)
        if kpi is None:
            continue

        if dry_run:
            log.info(
                "  [DRY-RUN] site_id=%d  actual=%s  expected=%s  PR=%s  avail=%s",
                kpi["site_id"],
                kpi["actual_kwh"],
                kpi["expected_kwh"],
                kpi["performance_ratio"],
                kpi["availability_pct"],
            )
            results.append(kpi)
            continue

        # UPSERT
        conn2 = get_connection("om")
        try:
            cur2 = conn2.cursor()
            try:
                cur2.execute(
                    """
                    INSERT INTO performance_kpi_daily
                        (site_id, report_date, actual_kwh, expected_kwh,
                         performance_ratio, availability_pct,
                         yield_gap_kwh, yield_gap_usd)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (site_id, report_date)
                    DO UPDATE SET
                        actual_kwh        = EXCLUDED.actual_kwh,
                        expected_kwh      = EXCLUDED.expected_kwh,
                        performance_ratio = EXCLUDED.performance_ratio,
                        availability_pct  = EXCLUDED.availability_pct,
                        yield_gap_kwh     = EXCLUDED.yield_gap_kwh,
                        yield_gap_usd     = EXCLUDED.yield_gap_usd
                    """,
                    (
                        kpi["site_id"],
                        kpi["report_date"],
                        kpi["actual_kwh"],
                        kpi["expected_kwh"],
                        kpi["performance_ratio"],
                        kpi["availability_pct"],
                        kpi["yield_gap_kwh"],
                        kpi["yield_gap_usd"],
                    ),
                )
                conn2.commit()
                results.append(kpi)
            finally:
                try:
                    cur2.close()
                except Exception:
                    pass
        finally:
            try:
                conn2.close()
            except Exception:
                pass

    if not dry_run:
        log.info("Wrote %d KPI rows for %s", len(results), date_str)

    # ── Non-AE providers: actuals via the monitoring layer ──────────────
    # Entities served by enphase/solaredge/etc. have no CF feed, so the
    # AE-derived loop above never sees them. This leg replaces
    # oem_adapter_ingest's direct performance_kpi_daily write (it was the
    # ONLY actuals source for R1001) and restores the one-writer rule:
    # this script is performance_kpi_daily's single writer.
    results.extend(_provider_actuals(report_date, dry_run=dry_run, health=health))
    return results


_ENV_SITE_REF = {"enphase": "ENPHASE_SYSTEM_ID", "tesla": "TESLA_ENERGY_SITE_ID"}


def sum_entity_actuals(parts: list[dict]) -> tuple[float | None, str]:
    """Combine one entity's per-binding results into a single day total.

    ``parts`` is ``[{"binding": str, "kwh": float | None, "error": str | None}]``.
    An entity served by two bindings (two inverter brands, two meters) has a
    day total equal to their SUM -- the loop used to upsert once per binding,
    so the last binding silently overwrote the others. If ANY binding has no
    value the total is UNKNOWN: a partial sum is a lower bound, and storing it
    would read as a measured shortfall.

    Returns ``(total | None, reason)``.
    """
    if not parts:
        return None, "no bindings"
    missing = [p for p in parts if p.get("kwh") is None]
    if missing:
        why = "; ".join(f"{p['binding']}: {p.get('error') or 'no measured energy'}"
                        for p in missing)
        return None, why
    return round(sum(float(p["kwh"]) for p in parts), 2), ""


def _provider_actuals(report_date: date, dry_run: bool = False,
                      health: RunHealth | None = None) -> list[dict]:
    """actual_kwh for sites whose PRIMARY feed is a non-AlsoEnergy provider,
    via the equipment map + provider layer. Writes the actual side only --
    expected/gap stay NULL until a baseline exists (unchanged semantics from
    the retired oem_adapter_ingest write).

    Bindings are aggregated PER ENTITY (``project_co``) before the write. A
    fetch that raises (an expired token is a ``ProviderAuthError``, not an
    empty day) leaves that entity UNKNOWN; if EVERY non-AlsoEnergy fetch
    failed the run is degraded (exit 2).

    Known limit: one provider object per provider name is built from the
    environment. ``monitoring_sources.credential_ref`` is carried on the
    binding but nothing in the repo resolves it to per-site credentials yet.
    """
    import os
    try:
        from core.providers.monitoring.capabilities import Capability
        from core.providers.monitoring.factory import get_monitoring_provider
        from core.providers.monitoring.resolver import all_bindings
    except ImportError as e:
        log.info("Provider layer unavailable -- skipping non-AE actuals: %s", e)
        return []

    try:
        bindings = [b for b in all_bindings()
                    if b.role == "primary" and b.provider != "alsoenergy"]
    except Exception as e:
        log.info("Equipment map unreadable -- skipping non-AE actuals: %s", e)
        return []

    day_iso = report_date.isoformat()
    providers: dict = {}
    parts_by_entity: dict[str, list[dict]] = {}
    attempted = failed = 0

    for b in bindings:
        label = f"{b.site_name}/{b.provider}"
        parts_by_entity.setdefault(b.project_co, [])
        ext_id = b.external_site_id or os.environ.get(
            _ENV_SITE_REF.get(b.provider, ""), "")
        if not ext_id:
            log.info("No external site id for %s -- skipped", label)
            parts_by_entity[b.project_co].append(
                {"binding": label, "kwh": None, "error": "no external site id"})
            continue
        provider = providers.get(b.provider)
        if provider is None:
            try:
                provider = providers[b.provider] = get_monitoring_provider(b.provider)
            except ValueError as e:
                log.info("Provider %s unavailable for %s: %s", b.provider, label, e)
                parts_by_entity[b.project_co].append(
                    {"binding": label, "kwh": None, "error": str(e)})
                continue
        if Capability.ENERGY_DAILY not in provider.capabilities:
            log.info("%s declares no daily energy -- skipped for %s",
                     b.provider, b.site_name)
            parts_by_entity[b.project_co].append(
                {"binding": label, "kwh": None, "error": "no daily-energy capability"})
            continue
        attempted += 1
        try:
            rows = provider.get_energy_production(ext_id, report_date, report_date)
        except NotImplementedError as e:      # incl. CapabilityError
            attempted -= 1
            log.info("%s cannot serve energy for %s: %s", b.provider, b.site_name, e)
            parts_by_entity[b.project_co].append(
                {"binding": label, "kwh": None, "error": str(e)})
            continue
        except Exception as e:
            failed += 1
            log.warning("%s energy fetch failed for %s: %s", b.provider, b.site_name, e)
            print(f"WARNING: {label} energy fetch failed: {e}")
            parts_by_entity[b.project_co].append(
                {"binding": label, "kwh": None, "error": f"fetch failed: {e}"})
            continue
        kwh = next((r.get("energy_kwh") for r in rows
                    if str(r.get("timestamp", ""))[:10] == day_iso), None)
        parts_by_entity[b.project_co].append(
            {"binding": label, "kwh": kwh,
             "error": None if kwh is not None else "no measured energy that day"})

    if health is not None and attempted and failed == attempted:
        health.degraded(
            f"every non-AlsoEnergy energy fetch failed ({failed}/{attempted}) for "
            f"{day_iso} -- credentials expired or provider unreachable; no actuals "
            f"were written for those entities")

    results: list[dict] = []
    for project_co, parts in parts_by_entity.items():
        total, why = sum_entity_actuals(parts)
        if total is None:
            log.info("No complete energy for %s on %s -- nothing written "
                     "(unknown is not zero): %s", project_co, day_iso, why)
            continue
        entry = {"site_id": None, "report_date": day_iso, "actual_kwh": total,
                 "project_co": project_co,
                 "provider": "+".join(sorted({p["binding"].split("/")[-1] for p in parts}))}
        conn = get_connection("om")
        try:
            cur = conn.cursor()
            cur.execute("SELECT site_id FROM site_registry WHERE project_co = %s",
                        (project_co,))
            row = cur.fetchone()
            if not row:
                continue
            entry["site_id"] = row["site_id"]
            if dry_run:
                log.info("  [DRY-RUN] %s: actual=%.1f", project_co, entry["actual_kwh"])
                results.append(entry)
                continue
            cur.execute(
                """
                INSERT INTO performance_kpi_daily (site_id, report_date, actual_kwh)
                VALUES (%s, %s, %s)
                ON CONFLICT (site_id, report_date) DO UPDATE SET
                    actual_kwh = EXCLUDED.actual_kwh
                """,
                (entry["site_id"], day_iso, entry["actual_kwh"]))
            conn.commit()
            results.append(entry)
        finally:
            conn.close()
    if results and not dry_run:
        log.info("Wrote %d provider-layer actuals rows", len(results))
    return results


def populate_backfill(days: int, dry_run: bool = False,
                      health: RunHealth | None = None) -> list[dict]:
    """Recompute KPIs for the last *days* calendar days (excl. today).

    Only the NEWEST day (yesterday) is required to have CF data; an older day
    with none is a gap the feed never filled, which is exactly what this
    window exists to tolerate and retry.
    """
    all_results = []
    today = date.today()
    for i in range(days, 0, -1):
        d = today - timedelta(days=i)
        results = populate_daily(d, dry_run=dry_run, health=health,
                                 require_sites=(i == 1))
        all_results.extend(results)
    log.info("Window complete: %d rows across %d days", len(all_results), days)
    return all_results


def populate_month(year: int, month: int, dry_run: bool = False,
                   health: RunHealth | None = None) -> list[dict]:
    """Populate KPIs for every day in the given calendar month.

    Only days that already have cf_daily_summary data yield rows — the CF
    daily brief is the upstream source, so days it never covered are silently
    skipped. Intended to run on the 2nd for the *previous* month, so a full
    month of logger KPIs is ready when PPA invoices (for prior-month energy)
    are generated.
    """
    days_in_month = calendar.monthrange(year, month)[1]
    today = date.today()
    all_results = []
    for day in range(1, days_in_month + 1):
        d = date(year, month, day)
        if d >= today:   # never compute today or future days
            break
        all_results.extend(populate_daily(d, dry_run=dry_run, health=health))
    log.info("Month %04d-%02d complete: %d rows written", year, month, len(all_results))
    return all_results


# ── CLI ────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Populate performance_kpi_daily")
    parser.add_argument("--date", help="Specific date YYYY-MM-DD (that day only)")
    parser.add_argument("--window", type=int, default=None,
                        help=f"Recompute the trailing N days ending yesterday "
                             f"(default {DEFAULT_WINDOW_DAYS}; idempotent upsert)")
    parser.add_argument("--backfill", type=int, help="Backfill last N days")
    parser.add_argument("--month", help="Populate full calendar month YYYY-MM")
    parser.add_argument("--prev-month", action="store_true",
                        help="Populate the previous calendar month")
    parser.add_argument("--dry-run", action="store_true", help="Compute but don't write")
    args = parser.parse_args(argv)

    health = RunHealth("kpi_compute")
    if args.prev_month:
        from core.finance.period import previous_period
        y, m = previous_period(date.today())
        populate_month(y, m, dry_run=args.dry_run, health=health)
    elif args.month:
        y, m = (int(p) for p in args.month.split("-"))
        populate_month(y, m, dry_run=args.dry_run, health=health)
    elif args.backfill:
        populate_backfill(args.backfill, dry_run=args.dry_run, health=health)
    elif args.date:
        populate_daily(date.fromisoformat(args.date), dry_run=args.dry_run,
                       health=health, require_sites=True)
    else:
        populate_backfill(args.window or DEFAULT_WINDOW_DAYS,
                          dry_run=args.dry_run, health=health)

    health.print_summary()
    return health.exit_code()


if __name__ == "__main__":
    sys.exit(main())
