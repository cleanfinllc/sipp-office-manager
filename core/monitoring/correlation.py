"""A3 — Cross-inverter correlation filter.

Given a site's inverter trends, classify a uniform sector-wide drop as
weather/grid transient and suppress single-inverter tickets. Writes
suppression records to alert_correlation_log.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Optional

logger = logging.getLogger(__name__)


# A weather or grid transient is, by definition, short. Once a uniform drop
# has persisted this many days it is a site-wide OUTAGE (main breaker, utility
# disconnect, dead gateway) and must reach dispatch, not be suppressed. Matches
# om-config `confirmation_days`, the gate Check 1 already applies before any
# dispatch; triage passes the configured value.
DEFAULT_MAX_TRANSIENT_DAYS = 3

# CF at or below this is "dead", not "reduced" (om-config
# `thresholds.non_working_cf_pct_max`; triage passes the configured value).
# Clouds, smoke and fog cut a site's output; they do not take every inverter
# to zero kWh. A majority of a site's inverters at ~0% CF is a catastrophic
# failure — main breaker, utility disconnect, fire, theft — and gets a truck
# roll on the day it is seen, never a transient classification.
DEFAULT_DEAD_CF_PCT_MAX = 0.5


def classify_site_drop(
    ae_site_name: str,
    report_date: date,
    inverter_count_affected: int,
    site_inverter_count: int,
    uniform_drop_pct: float,
    days_persisted: int = 0,
    max_transient_days: int = DEFAULT_MAX_TRANSIENT_DAYS,
    affected_avg_cf_pct: Optional[float] = None,
    dead_cf_pct_max: float = DEFAULT_DEAD_CF_PCT_MAX,
) -> dict:
    """
    Classify whether a multi-inverter drop is a site-wide transient.

    Two rules override the transient/curtailment suppression, in this order:

    1. **Dead site (immediate).** ``affected_avg_cf_pct`` is the mean CF of
       the affected inverters. When a majority of the site's inverters sit at
       or below ``dead_cf_pct_max`` the site is not producing at all. That is
       a catastrophic failure and is classified ``site_outage`` on the day it
       is observed — ``days_persisted`` is irrelevant.
    2. **Persistence.** A uniform *partial* drop that has lasted
       ``max_transient_days`` or longer is also ``site_outage``: a weather or
       grid transient does not last three days.

    Neither is ever suppressed. NVSD Hartley Westbrook produced 0 kWh on all
    four inverters for 14 days (2026-10-26 → 11-09) while this function
    called it a weather transient every morning and triage demoted the tickets
    out of dispatch's reach each time the CF feed re-raised them.

    Returns dict with keys: classification, confidence, suppressed, basis.
    """
    if site_inverter_count <= 0:
        return {
            "classification": "unknown",
            "confidence": 0.0,
            "suppressed": False,
            "basis": "no inverters registered",
        }

    affected_ratio = inverter_count_affected / site_inverter_count
    majority = affected_ratio > 0.5

    # Rule 1 — a dead site is an outage today, whatever the drop% says. The
    # drop% is derived from a trailing site average that is itself collapsing
    # during an outage (measured values of -600% and -43% on a site at 0 kWh),
    # so it is not trusted here; the inverters' own CF is.
    if (majority and affected_avg_cf_pct is not None
            and affected_avg_cf_pct <= dead_cf_pct_max):
        return {
            "classification": "site_outage",
            "confidence": round(min(affected_ratio * 0.99, 0.99), 2),
            "suppressed": False,
            "basis": (
                f"{inverter_count_affected}/{site_inverter_count} inverters at "
                f"{affected_avg_cf_pct:.1f}% CF (≤{dead_cf_pct_max:g}%) — site not "
                f"producing, catastrophic failure, immediate truck roll"
            ),
        }

    # Rule 2 — a uniform partial drop that has outlived any plausible
    # transient. Checked before either suppression branch so neither hides it.
    if (days_persisted >= max_transient_days
            and affected_ratio >= 0.6 and abs(uniform_drop_pct) > 15):
        return {
            "classification": "site_outage",
            "confidence": round(min(affected_ratio * 0.9, 0.99), 2),
            "suppressed": False,
            "basis": (
                f"{affected_ratio:.0%} of {site_inverter_count} inverters down "
                f"{abs(uniform_drop_pct):.0f}% for {days_persisted} days — "
                f"site-wide outage, not a transient"
            ),
        }

    # If all (or nearly all) inverters dropped uniformly → weather/grid transient
    if affected_ratio >= 0.8 and abs(uniform_drop_pct) > 30:
        return {
            "classification": "weather_transient",
            "confidence": round(min(affected_ratio * 0.9, 0.99), 2),
            "suppressed": True,
            "basis": (
                f"{affected_ratio:.0%} of {site_inverter_count} inverters dropped "
                f"{abs(uniform_drop_pct):.0f}% uniformly — likely weather/grid transient"
            ),
        }

    # If most inverters dropped but not uniformly → possible curtailment
    if affected_ratio >= 0.6 and abs(uniform_drop_pct) > 15:
        return {
            "classification": "curtailment",
            "confidence": round(affected_ratio * 0.7, 2),
            "suppressed": True,
            "basis": (
                f"{affected_ratio:.0%} of {site_inverter_count} inverters dropped "
                f"{abs(uniform_drop_pct):.0f}% — possible curtailment event"
            ),
        }

    # Otherwise → genuine single-inverter fault, don't suppress
    return {
        "classification": "genuine_fault",
        "confidence": round(1.0 - affected_ratio, 2),
        "suppressed": False,
        "basis": (
            f"Only {inverter_count_affected}/{site_inverter_count} inverters affected — "
            f"genuine fault"
        ),
    }


def run_daily_correlation(report_date: Optional[date] = None, dry_run: bool = False) -> list[dict]:
    """
    Run correlation analysis for all sites on a given date.
    Compares each inverter's CF to the site average to detect uniform drops.
    Writes results to alert_correlation_log.
    """
    from db.connection import get_connection

    if report_date is None:
        report_date = date.today()

    results = []

    # Get sites with CF data for the report date
    with get_connection("om") as conn:
        # Get CF summary per site
        sites = conn.execute(
            """SELECT ae_site_name, AVG(last_cf_pct) as avg_cf,
                      COUNT(*) as inverter_count
               FROM inverter_registry
               WHERE last_cf_date = ?
               GROUP BY ae_site_name""",
            (str(report_date),)
        ).fetchall()

    for site in sites:
        ae_site_name = site["ae_site_name"]
        avg_cf = site["avg_cf"] or 0
        site_inv_count = site["inverter_count"]

        # Get individual inverter CFs
        with get_connection("om") as conn:
            inverters = conn.execute(
                """SELECT ae_inverter_name, last_cf_pct, last_cf_status
                   FROM inverter_registry
                   WHERE ae_site_name = ? AND last_cf_date = ?""",
                (ae_site_name, str(report_date))
            ).fetchall()

        if not inverters:
            continue

        # Count how many are "non-working" or significantly below average
        affected = []
        for inv in inverters:
            cf = inv["last_cf_pct"] or 0
            status = (inv["last_cf_status"] or "").lower()
            if status in ("non-working", "underperforming") or (avg_cf > 0 and cf < avg_cf * 0.5):
                affected.append(inv["ae_inverter_name"])

        if not affected:
            continue

        # Calculate uniform drop percentage
        if avg_cf > 0:
            affected_avg = sum(
                inv["last_cf_pct"] or 0
                for inv in inverters
                if inv["ae_inverter_name"] in affected
            ) / len(affected)
            drop_pct = ((avg_cf - affected_avg) / avg_cf) * 100 if avg_cf else 0
        else:
            drop_pct = 100.0

        classification = classify_site_drop(
            ae_site_name=ae_site_name,
            report_date=report_date,
            inverter_count_affected=len(affected),
            site_inverter_count=site_inv_count,
            uniform_drop_pct=drop_pct,
        )

        result = {
            "ae_site_name": ae_site_name,
            "report_date": report_date,
            "inverter_count_affected": len(affected),
            "site_inverter_count": site_inv_count,
            "uniform_drop_pct": round(drop_pct, 1),
            **classification,
        }
        results.append(result)

        if dry_run:
            continue

        # Write to alert_correlation_log
        with get_connection("om") as conn:
            conn.execute(
                """INSERT INTO alert_correlation_log
                   (ae_site_name, report_date, inverter_count_affected,
                    site_inverter_count, uniform_drop_pct, classification,
                    confidence, suppressed, basis)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (ae_site_name, report_date, classification)
                   DO UPDATE SET
                   confidence = EXCLUDED.confidence,
                   suppressed = EXCLUDED.suppressed,
                   basis = EXCLUDED.basis""",
                (ae_site_name, report_date, len(affected), site_inv_count,
                 round(drop_pct, 1), classification["classification"],
                 classification["confidence"], classification["suppressed"],
                 classification["basis"])
            )

    return results