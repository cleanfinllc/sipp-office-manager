#!/usr/bin/env python3
"""
D3 Meter True-Up — compare data-logger telemetry vs revenue-grade meter readings.
Computes variance and flags high-variance sites for investigation.
"""
import argparse
import calendar
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from db.connection import get_connection


def compute_variance(meter_kwh: float, logger_kwh: float, logger_days: int | None,
                     days_in_month: int | None):
    """``(variance_kwh, variance_pct)``, or ``(None, None)`` when not comparable.

    Unknown is not zero (D5). A logger with no data used to produce variance 0
    (a "perfect match"), and a logger month missing days was compared with a
    full meter month as if it were whole. Both are NULL now; ``logger_days``
    in the stored row says which.
    """
    if not logger_kwh:
        return None, None
    if (logger_days is not None and days_in_month
            and logger_days < days_in_month):
        return None, None
    variance = meter_kwh - logger_kwh
    return round(variance, 2), round(variance / logger_kwh * 100, 2)


def run_trueup(site_id: int | None, period_year: int, period_month: int,
               logger_kwh: float | None, meter_kwh: float | None,
               dry_run: bool = False, logger_days: int | None = None,
               days_in_month: int | None = None) -> list[dict]:
    """
    Run meter true-up for a given site and period.
    If logger_kwh/meter_kwh not provided, try to read from warehouse data.

    ``logger_days`` / ``days_in_month`` say how much of the month the logger
    covers; see :func:`compute_variance`.
    """
    results = []
    if days_in_month is None:
        days_in_month = calendar.monthrange(period_year, period_month)[1]

    if site_id and meter_kwh is not None:
        # Direct comparison mode. A site with a meter reading but no logger kWh
        # is still THIS site's result (logger 0, flagged by the caller as
        # NO LOGGER DATA). It used to fall through to auto mode, which re-ran
        # every site in the portfolio from inside one site's loop iteration.
        logger_kwh = float(logger_kwh or 0)
        meter_kwh = float(meter_kwh)
        variance_kwh, variance_pct = compute_variance(
            meter_kwh, logger_kwh, logger_days, days_in_month)

        project_co = None
        with get_connection("om") as conn:
            row = conn.execute(
                "SELECT project_co FROM site_registry WHERE site_id = ?",
                (site_id,)
            ).fetchone()
            project_co = row["project_co"] if row else f"site_{site_id}"  # RealDictRow

        results.append({
            "site_id": site_id,
            "project_co": project_co,
            "period_year": period_year,
            "period_month": period_month,
            "logger_kwh": logger_kwh,
            "meter_kwh": meter_kwh,
            "variance_kwh": variance_kwh,
            "variance_pct": variance_pct,
            "logger_days": logger_days,
        })
    else:
        # Auto mode: compare warehouse PPA revenue kWh vs performance KPI actual kWh
        with get_connection("om") as conn:
            # Get all sites with data
            rows = conn.execute(
                """SELECT sr.site_id, sr.project_co,
                          COALESCE(SUM(pk.actual_kwh), 0) as logger_kwh,
                          COUNT(DISTINCT pk.report_date)
                              FILTER (WHERE pk.actual_kwh IS NOT NULL) as logger_days
                   FROM site_registry sr
                   LEFT JOIN performance_kpi_daily pk
                       ON sr.site_id = pk.site_id
                       AND EXTRACT(YEAR FROM pk.report_date) = ?
                       AND EXTRACT(MONTH FROM pk.report_date) = ?
                   GROUP BY sr.site_id, sr.project_co""",
                (period_year, period_month)
            ).fetchall()

        # Rows are dicts (RealDictRow): tuple-unpacking one yields its KEYS,
        # so log_kwh was the string "logger_kwh" and the subtraction raised.
        for r in rows:
            sid, llc, log_kwh = r["site_id"], r["project_co"], r["logger_kwh"]
            n_days = r.get("logger_days")
            n_days = int(n_days) if n_days is not None else None
            # Get meter (invoice) kWh from warehouse
            meter = 0
            try:
                with get_connection("office_manager") as conn:
                    row = conn.execute(
                        """SELECT COALESCE(SUM(kwh_usage), 0) FROM fact_ppa_revenue
                           WHERE project_co = ? AND invoice_year = ? AND invoice_month = ?""",
                        (llc, period_year, period_month)
                    ).fetchone()
                    meter = float(list(row.values())[0] if row else 0)  # RealDictRow (COALESCE alias)
            except Exception:
                pass

            # SUM() over numeric comes back as Decimal; float - Decimal raises too.
            log_val = float(log_kwh or 0)
            variance_kwh, variance_pct = compute_variance(
                meter, log_val, n_days, days_in_month)

            results.append({
                "site_id": sid,
                "project_co": llc,
                "period_year": period_year,
                "period_month": period_month,
                # No logger day in the month is UNKNOWN, not zero production:
                # a stored 0 rendered September 2026 as -100% for five LLCs.
                "logger_kwh": None if (not log_val and not n_days) else round(log_val, 2),
                "meter_kwh": round(meter, 2),
                "variance_kwh": variance_kwh,
                "variance_pct": variance_pct,
                "logger_days": n_days,
            })

    # Filter out zero-data rows
    results = [r for r in results if (r["logger_kwh"] or 0) > 0 or r["meter_kwh"] > 0]

    if dry_run:
        return results

    # Write to meter_trueup
    for r in results:
        with get_connection("om") as conn:
            conn.execute(
                """INSERT INTO meter_trueup
                   (project_co, site_id, period_year, period_month,
                    logger_kwh, meter_kwh, variance_kwh, variance_pct, logger_days)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (site_id, period_year, period_month) DO UPDATE SET
                   logger_kwh = EXCLUDED.logger_kwh,
                   meter_kwh = EXCLUDED.meter_kwh,
                   variance_kwh = EXCLUDED.variance_kwh,
                   variance_pct = EXCLUDED.variance_pct,
                   logger_days = EXCLUDED.logger_days""",
                (r["project_co"], r["site_id"], r["period_year"], r["period_month"],
                 r["logger_kwh"], r["meter_kwh"], r["variance_kwh"], r["variance_pct"],
                 r.get("logger_days"))
            )

    return results


def main():
    parser = argparse.ArgumentParser(description="Meter True-Up (D3)")
    parser.add_argument("--site-id", type=int, help="Specific site_id")
    parser.add_argument("--year", type=int, default=date.today().year)
    parser.add_argument("--month", type=int, default=date.today().month)
    parser.add_argument("--logger-kwh", type=float, help="Override logger kWh")
    parser.add_argument("--meter-kwh", type=float, help="Override meter kWh")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    print(f"=== Meter True-Up — {args.year}-{args.month:02d} ===")

    results = run_trueup(
        site_id=args.site_id,
        period_year=args.year,
        period_month=args.month,
        logger_kwh=args.logger_kwh,
        meter_kwh=args.meter_kwh,
        dry_run=args.dry_run,
    )

    for r in results:
        vp = r["variance_pct"]
        flag = ("NOT COMPARABLE" if vp is None
                else "⚠️ HIGH VAR" if abs(vp) > 5 else "✅ OK")
        lk = r["logger_kwh"]
        print(f"  {flag} {r['project_co']}: logger={'unknown' if lk is None else f'{lk:.0f}'} "
              f"meter={r['meter_kwh']:.0f} "
              f"var={'n/a' if vp is None else f'{vp:.1f}%'}")

    if args.dry_run:
        print(f"[DRY RUN] {len(results)} site(s) checked")
    else:
        print(f"[OK] {len(results)} true-up record(s) written")

    print("=== Meter True-Up Complete ===")


if __name__ == "__main__":
    main()
