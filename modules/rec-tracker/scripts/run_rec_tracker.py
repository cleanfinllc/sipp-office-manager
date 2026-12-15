#!/usr/bin/env python3
"""G2 — Environmental Asset & Tax Tracker (REC / SREC / ITC / MACRS).

For each entry in config/incentives.json:
  - Generate / refresh the MACRS depreciation schedule from the asset basis
    (persisted to depreciation_schedule).
  - Estimate REC/SREC issuance from monthly generation and persist pending
    certificates to environmental_assets.

Writes to finance_db (the owner of depreciation_schedule + environmental_assets,
read by the dashboard's /api/finance/depreciation and /api/finance/environmental
routes). Idempotent via ON CONFLICT upserts.
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from db.connection import get_connection
from core.finance.environmental import (
    compute_macrs_schedule,
    compute_itc,
    estimate_rec_revenue,
)

from core.config_loader import config_path
CONFIG_PATH = config_path("incentives.json")


def _load_incentives() -> list:
    try:
        data = json.loads(CONFIG_PATH.read_text())
        return data.get("incentives", [])
    except Exception as exc:  # graceful degradation — no config, nothing to do
        print(f"[rec_tracker] could not read {CONFIG_PATH}: {exc}")
        return []


def main():
    parser = argparse.ArgumentParser(description="REC / ITC / MACRS Tracker")
    parser.add_argument("--year", type=int, default=date.today().year)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    incentives = _load_incentives()
    if not incentives:
        print("[rec_tracker] no incentive entries configured — nothing to do.")
        # core.run_health.NOT_CONFIGURED_MARKER: recorded as not_configured
        # (grey tile), not as a success that tracked nothing.
        print("SIPP_NOT_CONFIGURED: no incentive entries in incentives.json — "
              "REC, ITC and MACRS depreciation are not being tracked")
        print("=== REC Tracker Complete ===")
        return

    dep_rows = 0
    rec_rows = 0
    for entry in incentives:
        llc = entry.get("project_co")
        if not llc:
            continue
        basis = float(entry.get("asset_basis", 0) or 0)
        macrs_class = int(entry.get("macrs_class", 5))
        method = f"macrs_{macrs_class}yr"
        itc = compute_itc(basis, float(entry.get("itc_pct", 30.0)))
        schedule = compute_macrs_schedule(itc["reduced_basis"], macrs_class)

        # REC estimate from configured monthly generation
        annual_mwh = float(entry.get("annual_mwh", 0) or 0)
        rec_price = float(entry.get("rec_price_per_mwh", 0) or 0)
        rec = estimate_rec_revenue(annual_mwh, rec_price,
                                   float(entry.get("srec_price", 0) or 0))

        if args.dry_run:
            print(f"[DRY RUN] {llc}: ITC=${itc['credit_amount']:,.0f}, "
                  f"basis=${itc['reduced_basis']:,.0f}, "
                  f"MACRS yr1=${schedule[0]['dep_expense']:,.0f}, "
                  f"REC=${rec['total_env_revenue']:,.0f}")
            continue

        with get_connection("finance") as conn:
            for row in schedule:
                conn.execute(
                    """INSERT INTO depreciation_schedule
                       (project_co, asset_type, basis_amount, year, dep_expense, accumulated)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT (project_co, asset_type, year) DO UPDATE SET
                         basis_amount=EXCLUDED.basis_amount,
                         dep_expense=EXCLUDED.dep_expense,
                         accumulated=EXCLUDED.accumulated""",
                    (llc, method, itc["reduced_basis"], row["year"],
                     row["dep_expense"], row["accumulated"]),
                )
                dep_rows += 1

            if annual_mwh > 0:
                conn.execute(
                    """INSERT INTO environmental_assets
                       (project_co, asset_type, vintage_year, quantity, unit_price, status, registry)
                       VALUES (?, ?, ?, ?, ?, 'pending', ?)
                       ON CONFLICT (project_co, asset_type, vintage_year)
                       DO UPDATE SET quantity = EXCLUDED.quantity,
                                     unit_price = EXCLUDED.unit_price,
                                     registry = EXCLUDED.registry
                       WHERE environmental_assets.status = 'pending'""",
                    (llc, entry.get("rec_type", "rec"), args.year,
                     annual_mwh, rec_price, entry.get("registry")),
                )
                rec_rows += 1
        print(f"[OK] {llc}: {len(schedule)} MACRS years, "
              f"ITC=${itc['credit_amount']:,.0f}, REC=${rec['total_env_revenue']:,.0f}")

    print(f"\n=== REC Tracker Complete — {dep_rows} depreciation rows, {rec_rows} REC entries ===")


if __name__ == "__main__":
    main()
