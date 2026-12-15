#!/usr/bin/env python3
"""Tax Equity Partnership Flip — compute allocations, capital accounts, flip date.

Writes only from REAL inputs (Q5). It used to fall back to $100,000 cash flow and
$80,000 tax income when the config had no estimate, and passed the calendar year
where the engine expects the partnership year (1..6), so ITC and MACRS were
always 0 — production ended up with one placeholder row. Now a partnership with
any missing input is REFUSED by name (exit 2), nothing is written for it, and
the partnership row itself is created by ``scripts/sync_finance_terms.py``, not
here.
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from core.finance.tax_equity import (compute_annual_allocations, partnership_year,
                                     required_inputs_missing)
from core.run_health import RunHealth
from db.connection import get_connection


def main():
    parser = argparse.ArgumentParser(description="Tax Equity engine")
    parser.add_argument("--year", type=int, help="Calendar year to compute (default=current)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    target_year = args.year or date.today().year
    health = RunHealth("tax_equity")
    from core.config_loader import config_path
    cfg_path = config_path("tax-equity.json")
    if not cfg_path.exists():
        print("[WARN] tax-equity.json not found")
        health.degraded("tax-equity.json not found")
        health.print_summary()
        return health.exit_code()

    with open(cfg_path) as f:
        partnerships = json.load(f).get("partnerships", [])

    for p in partnerships:
        health.attempt()
        name = p.get("project_co", "?")
        # Bridge config vocabulary -> engine vocabulary. The config stores
        # pre-flip shares as investor_share_pct/sponsor_share_pct; the engine
        # reads pre_flip_sponsor_pct.
        p.setdefault("pre_flip_sponsor_pct", p.get("sponsor_share_pct", 5))

        missing = required_inputs_missing(p)
        year_n = partnership_year(p, target_year)
        if year_n is None and "placed_in_service_date" not in missing:
            missing.append(f"partnership year {target_year} is before the "
                           f"placed-in-service year")
        if missing:
            print(f"[REFUSED] {name}: no real inputs for {target_year} "
                  f"({'; '.join(missing)}) - nothing written")
            health.fail(f"{name}: refused - {'; '.join(missing)}")
            continue

        with get_connection("finance") as conn:
            row = conn.execute(
                "SELECT partnership_id FROM tax_equity_partnerships WHERE project_co = ?",
                (p["project_co"],)
            ).fetchone()
        if not row:
            print(f"[REFUSED] {name}: no tax_equity_partnerships row - run "
                  f"scripts/sync_finance_terms.py first")
            health.fail(f"{name}: partnership row missing")
            continue
        p["partnership_id"] = row["partnership_id"]

        alloc = compute_annual_allocations(
            p, float(p["annual_cash_flow_estimate"]),
            float(p["annual_tax_income_estimate"]), year_n)
        alloc["period_year"] = target_year     # stored by calendar year

        if args.dry_run:
            print(f"[DRY RUN] {name}: partnership year {year_n}, "
                  f"sponsor=${alloc['cash_dist_sponsor']}, TE=${alloc['cash_dist_te']}, "
                  f"ITC=${alloc['itc_allocated']}, MACRS=${alloc['macrs_depreciation']}")
            continue

        with get_connection("finance") as conn:
            conn.execute(
                """INSERT INTO te_allocations (partnership_id, period_year, period_month,
                   cash_dist_sponsor, cash_dist_te, tax_income_sponsor, tax_income_te,
                   itc_allocated, macrs_depreciation)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (partnership_id, period_year, period_month) DO UPDATE SET
                   cash_dist_sponsor=EXCLUDED.cash_dist_sponsor,
                   cash_dist_te=EXCLUDED.cash_dist_te,
                   tax_income_sponsor=EXCLUDED.tax_income_sponsor,
                   tax_income_te=EXCLUDED.tax_income_te,
                   itc_allocated=EXCLUDED.itc_allocated,
                   macrs_depreciation=EXCLUDED.macrs_depreciation""",
                (alloc["partnership_id"], alloc["period_year"], alloc["period_month"] or 0,
                 alloc["cash_dist_sponsor"], alloc["cash_dist_te"],
                 alloc["tax_income_sponsor"], alloc["tax_income_te"],
                 alloc["itc_allocated"], alloc["macrs_depreciation"])
            )
        print(f"[OK] {name}: allocation written for {target_year} "
              f"(partnership year {year_n})")

    print("=== Tax Equity Complete ===")
    health.print_summary()
    return health.exit_code()


if __name__ == "__main__":
    sys.exit(main())
