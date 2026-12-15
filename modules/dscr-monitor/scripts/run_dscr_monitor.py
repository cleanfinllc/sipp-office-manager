#!/usr/bin/env python3
"""DSCR Monitor — monthly DSCR computation and covenant compliance checking.

Unknown is not zero (D5). A month with no P&L row, no schedule, or no usable
bank balances is UNKNOWN: it is named in the output, nothing is written for it,
and the run exits 2. Each run recomputes the trailing three closed months so a
late P&L row or a corrected schedule reaches the table.
"""
import argparse
import sys
from pathlib import Path
from datetime import date

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from core.finance.period import previous_period, require_closed, trailing_months
from core.run_health import RunHealth
from db.connection import get_connection
from core.finance.dscr import (compute_monthly_dscr_for_llc, compute_cfads,
                               compute_cfads_from_bank, compute_portfolio_dscr,
                               compute_period_dscr, pick_month_end_balance,
                               FREQ_MONTHS, STATUS_NO_DEBT_SERVICE)

RECOMPUTE_MONTHS = 3
BANK_MAX_GAP_DAYS = 7


def _entity_cfg(project_co: str) -> dict:
    """entities.json entry for this LLC, or {}."""
    from core.config_loader import get_config
    for e in (get_config("entities") or {}).get("entities", []):
        if e.get("legal_name") == project_co:
            return e
    return {}


def _bank_balance_delta(project_co: str, year: int, month: int):
    """(delta, account) for the month, or (None, reason).

    Selects the operating account's balances by ``as_of_date`` nearest each
    month-end (within BANK_MAX_GAP_DAYS). It used to select by the ``month``
    label, but cash management runs on the 25th and labels rows with the NEXT
    month, so DSCR for October read the change from 25 Aug to 25 Sep. Rows with
    no as_of_date, or none near a month-end, make the month UNKNOWN.
    """
    prev_y, prev_m = trailing_months(year, month, 2)[0]
    with get_connection("office_manager") as conn:
        rows = conn.execute(
            """SELECT as_of_date, account_number, balance FROM cash_balances
               WHERE project_co = ? AND account_type = 'operating'
                 AND as_of_date IS NOT NULL""",
            (project_co,),
        ).fetchall()
    rows = [dict(r) for r in rows]
    for acct in sorted({r["account_number"] for r in rows}):
        mine = [r for r in rows if r["account_number"] == acct]
        cur = pick_month_end_balance(mine, year, month, BANK_MAX_GAP_DAYS)
        prv = pick_month_end_balance(mine, prev_y, prev_m, BANK_MAX_GAP_DAYS)
        if cur and prv:
            return cur[0] - prv[0], acct
    return None, (f"no operating balance read within {BANK_MAX_GAP_DAYS} days of "
                  f"both {prev_y}-{prev_m:02d} and {year}-{month:02d} month-end")


def resolve_target_period(year, month, today: date) -> tuple[int, int]:
    """The (year, month) to compute. Defaults to the last CLOSED month.

    The old default kept ``today.year`` while wrapping the month to 12, so on
    2027-01-05 it computed 2027-12. A period that has not finished is refused.
    Raises ValueError (caller exits non-zero).
    """
    py, pm = previous_period(today)
    if year is None and month is None:
        return py, pm
    ty = year if year is not None else py
    tm = month if month is not None else (pm if ty == py else 12)
    if not 1 <= tm <= 12:
        raise ValueError(f"month out of range: {tm}")
    require_closed(ty, tm, today)
    return ty, tm


def _load_covenants(conn, project_co: str) -> list:
    covenants = []
    # Two ways a covenant reaches an entity: through its debt instrument
    # (a loan) or attached to the entity itself (a sale-leaseback, which
    # has no instrument).
    for row in conn.execute(
        """SELECT c.covenant_type, c.threshold, c.operator, c.measurement_freq
           FROM covenants c
           JOIN debt_instruments di ON c.instrument_id = di.id
           WHERE di.project_co = ?
           UNION ALL
           SELECT c.covenant_type, c.threshold, c.operator, c.measurement_freq
           FROM covenants c
           WHERE c.project_co = ?""",
        (project_co, project_co)
    ).fetchall():
        ctype = row["covenant_type"]
        # rent_coverage maps to the dscr metric on purpose: for a
        # sale-leaseback SPV the debt service IS the lease rent.
        metric = ("dscr" if ctype in ("dscr", "min_dscr", "rent_coverage")
                  else ctype)
        covenants.append({"metric": metric, "threshold": row["threshold"],
                          "operator": row["operator"] or ">=",
                          "measurement_freq": row["measurement_freq"]})
    return covenants


def _month_inputs(conn, project_co: str, year: int, month: int):
    """(debt_service, lease_rent, schedule_rows) for the month.

    schedule_rows == 0 means the schedules say nothing about this month; the
    caller reports NO DEBT SERVICE SCHEDULED instead of a ratio against 0.
    """
    ds_row = conn.execute(
        """SELECT COUNT(*) AS n,
                  SUM(COALESCE(ds.principal_payment, 0)
                      + COALESCE(ds.interest_payment, 0)) AS total
           FROM debt_schedule ds
           JOIN debt_instruments di ON ds.instrument_id = di.id
           WHERE di.project_co = ? AND EXTRACT(YEAR FROM ds.payment_date) = ?
             AND EXTRACT(MONTH FROM ds.payment_date) = ?""",
        (project_co, year, month)
    ).fetchone()
    rent_row = conn.execute(
        """SELECT COUNT(*) AS n, SUM(s.rent_due) AS total FROM slb_schedule s
           JOIN sale_leasebacks slb ON s.slb_id = slb.slb_id
           WHERE slb.project_co = ? AND EXTRACT(YEAR FROM s.due_date) = ?
             AND EXTRACT(MONTH FROM s.due_date) = ?""",
        (project_co, year, month)
    ).fetchone()
    n = int(ds_row["n"] or 0) + int(rent_row["n"] or 0)
    return (float(ds_row["total"] or 0), float(rent_row["total"] or 0), n)


def _month_cfads(project_co: str, year: int, month: int, debt_plus_rent: float):
    """(cfads or None, note). None = not measurable; never 0."""
    with get_connection("office_manager") as conn:
        pnl_row = conn.execute(
            """SELECT net_income FROM monthly_pnl
               WHERE project_co = ? AND invoice_year = ? AND invoice_month = ?""",
            (project_co, year, month)
        ).fetchone()
    cfads_source = (_entity_cfg(project_co).get("cfads_source") or "pnl").lower()

    if cfads_source == "bank_delta":
        # No fallback to the accrual figure: the entity is configured for
        # bank_delta because invoice-derived CFADS understates it badly.
        delta, acct = _bank_balance_delta(project_co, year, month)
        if delta is None:
            return None, f"bank_delta unavailable: {acct}"
        return (compute_cfads_from_bank(delta, debt_plus_rent),
                f"bank_delta {acct} ({delta:+,.0f})")

    if pnl_row is None or pnl_row["net_income"] is None:
        return None, f"no monthly_pnl row for {year}-{month:02d}"
    return compute_cfads(net_income=float(pnl_row["net_income"])), "pnl"


def _fmt(v, spec=".2f"):
    return "n/a" if v is None else format(v, spec)


def _write_result(result: dict) -> None:
    with get_connection("finance") as conn:
        conn.execute(
            """INSERT INTO dscr_results (project_co, period_year, period_month, cfads,
               debt_service, dscr, covenant_min, breach, measurement_freq, indicative)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (project_co, period_year, period_month) DO UPDATE SET
               cfads=EXCLUDED.cfads, debt_service=EXCLUDED.debt_service,
               dscr=EXCLUDED.dscr, breach=EXCLUDED.breach,
               -- covenant_min must be refreshed too: rows created before any
               -- covenant existed kept covenant_min=0 forever and the lender
               -- pack's DSCR sheet disagreed with its compliance sheet.
               covenant_min=EXCLUDED.covenant_min,
               measurement_freq=EXCLUDED.measurement_freq,
               indicative=EXCLUDED.indicative""",
            (result["project_co"], result["period_year"], result["period_month"],
             result["cfads"], result["debt_service"], result["dscr"],
             result["covenant_min"], result["breach"],
             result.get("measurement_freq"), result.get("indicative"))
        )


def _binding_lines(project_co: str, year: int, month: int, covenants: list,
                   overlay: dict | None) -> list:
    """Binding covenant status from the trailing window matching each
    covenant's test frequency (Q4) — the only source of a PASS/FAIL verdict."""
    out = []
    dscr_covs = [c for c in covenants if c["metric"] == "dscr"]
    if not dscr_covs:
        return out
    with get_connection("finance") as conn:
        rows = [dict(r) for r in conn.execute(
            """SELECT period_year, period_month, cfads, debt_service
               FROM dscr_results WHERE project_co = ?""", (project_co,)).fetchall()]
    if overlay:
        rows = [r for r in rows if (r["period_year"], r["period_month"])
                != (overlay["period_year"], overlay["period_month"])] + [overlay]
    for c in dscr_covs:
        freq = c.get("measurement_freq") or "quarterly"
        n = FREQ_MONTHS.get(freq, 3)
        res = compute_period_dscr(rows, year, month, n, c["threshold"], c["operator"])
        detail = (f"missing {', '.join(res['missing'])}" if res["missing"]
                  else f"DSCR {_fmt(res['dscr'])} vs {c['operator']} {c['threshold']}")
        out.append(f"    binding {freq} test (trailing {n}m to {res['end']}): "
                   f"{res['status']} ({detail})")
    return out


def main():
    parser = argparse.ArgumentParser(description="DSCR / Covenant Monitor")
    parser.add_argument("--year", type=int)
    parser.add_argument("--month", type=int)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    today = date.today()
    try:
        target_year, target_month = resolve_target_period(args.year, args.month, today)
    except ValueError as exc:
        print(f"[DSCR] REFUSED: {exc}")
        sys.exit(2)

    health = RunHealth("dscr_monitor")
    window = trailing_months(target_year, target_month, RECOMPUTE_MONTHS)

    # Get all LLCs with debt or lease obligations
    results = []   # target-month results, for the portfolio summary
    with get_connection("finance") as conn:
        llcs = conn.execute(
            "SELECT DISTINCT project_co FROM debt_instruments UNION SELECT DISTINCT project_co FROM sale_leasebacks"
        ).fetchall()

    for r in llcs:  # RealDictRow — access by column name, never unpack
        project_co = r["project_co"]
        with get_connection("finance") as conn:
            covenants = _load_covenants(conn, project_co)

        last_result = None
        for (year, month) in window:
            is_target = (year, month) == (target_year, target_month)
            # The exit code answers "could the TARGET month be assessed?".
            # Trailing months are recomputed and their unknowns printed, but a
            # gap in an older month must not turn every scheduled run red.
            if is_target:
                health.attempt()
            label = f"{project_co} {year}-{month:02d}"
            with get_connection("finance") as conn:
                debt_service, lease_rent, n_sched = _month_inputs(
                    conn, project_co, year, month)

            cfads, cfads_note = _month_cfads(project_co, year, month,
                                             debt_service + lease_rent)
            if cfads is None:
                # UNKNOWN: nothing is written, so a stale or earlier value is
                # never replaced by a zero (and never by a guess).
                if is_target:
                    health.fail(f"{label}: CFADS UNKNOWN ({cfads_note}) - not written")
                print(f"[❔ UNKNOWN] {label}: CFADS not measurable ({cfads_note}); "
                      f"no row written"
                      + ("" if is_target else " (trailing month - reported, "
                                              "not counted in the exit code)"))
                continue

            result = compute_monthly_dscr_for_llc(
                project_co, year, month, cfads, debt_service, lease_rent, covenants)
            if n_sched == 0:
                # The schedules hold nothing for this month: say so, and store
                # the debt service as NOT KNOWN rather than as a real 0.00.
                result["status"] = STATUS_NO_DEBT_SERVICE
                result.update(debt_service=None, dscr=None, breach=None,
                              under_1x=False, indicative=False)
            if result["status"] == STATUS_NO_DEBT_SERVICE:
                if is_target:
                    health.degraded(
                        f"{label}: {STATUS_NO_DEBT_SERVICE} - cannot assess DSCR")
                else:
                    print(f"[❔ UNKNOWN] {label}: {STATUS_NO_DEBT_SERVICE} - cannot "
                          f"assess DSCR (trailing month - reported, not counted in "
                          f"the exit code)")
            if is_target:
                results.append(result)
            last_result = result if is_target else last_result

            if args.dry_run:
                print(f"[DRY RUN] {label}: DSCR={_fmt(result['dscr'])}, "
                      f"status={result['status'] or 'computed'}, breach={result['breach']}")
                continue

            _write_result(result)
            if not is_target:
                print(f"[recomputed] {label}: DSCR={_fmt(result['dscr'])} "
                      f"[cfads: {cfads_note}]")
                continue

            # Outcomes. A monthly reading is a MONTHLY INDICATOR unless the
            # covenant is tested monthly; the binding verdict is printed below.
            if result["status"]:
                status, note = f"❔ {result['status']}", "not assessed"
            elif result["breach"]:
                status, note = "⚠️ BREACH", f"min={result['covenant_min']:.2f}"
                if result.get("indicative"):
                    status = "📈 INDICATIVE"
                    note = (f"min={result['covenant_min']:.2f} (tested "
                            f"{result.get('measurement_freq') or 'quarterly'}; "
                            f"monthly reading is indicative, not a breach)")
            elif not result["has_covenant"]:
                status, note = "🔍 UNASSESSED", "no DSCR covenant configured"
                if result["under_1x"]:
                    status = "🚨 UNDER 1.0x"
                    note = ("no covenant configured, but CFADS does not cover debt "
                            "service")
            elif result["under_1x"]:
                status, note = "🚨 UNDER 1.0x", (f"min={result['covenant_min']:.2f} met, "
                                                 f"but CFADS < debt service")
            elif result.get("indicative"):
                status = "📊 MONTHLY INDICATOR"
                note = (f"min={result['covenant_min']:.2f}; tested "
                        f"{result.get('measurement_freq') or 'quarterly'} - not a "
                        f"covenant pass")
            else:
                status, note = "✅ OK", f"min={result['covenant_min']:.2f}"
            print(f"[{status}] {project_co}: DSCR={_fmt(result['dscr'])} ({note}) "
                  f"[cfads: {cfads_note}]")

        if last_result is not None and not args.dry_run:
            for line in _binding_lines(project_co, target_year, target_month,
                                       covenants, last_result):
                print(line)

    # Portfolio summary
    portfolio = compute_portfolio_dscr(results)
    unassessed = [r["project_co"] for r in results if not r["has_covenant"]]
    sub1x = [r["project_co"] for r in results if r["under_1x"]]
    print(f"\n=== Portfolio DSCR: {_fmt(portfolio['portfolio_dscr'])} | "
          f"{portfolio['breach_count']} breaches | "
          f"{portfolio['unknown_count']} unassessed month(s) ===")
    if sub1x:
        print(f"    🚨 {len(sub1x)} entity(ies) below 1.0x — CFADS does not cover "
              f"debt service: {', '.join(sub1x)}")
    if unassessed:
        print(f"    🔍 {len(unassessed)} entity(ies) with NO DSCR covenant configured "
              f"— not checked, not compliant: {', '.join(unassessed)}")
    print("=== DSCR Monitor Complete ===")
    health.print_summary()
    return health.exit_code()


if __name__ == "__main__":
    sys.exit(main())
