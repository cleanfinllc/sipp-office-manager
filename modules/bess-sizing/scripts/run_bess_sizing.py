#!/usr/bin/env python3
"""BESS Sizing Calculator — sweep scenarios with degradation model, save to bess_scenarios."""
import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from core.bess_calculator import sweep_bess_scenarios
from db.connection import get_connection


def main():
    parser = argparse.ArgumentParser(description="BESS Sizing Calculator")
    parser.add_argument("--llc", required=True, help="Project Co to size for")
    parser.add_argument("--peak-kw", type=float, default=100, help="Peak load kW")
    parser.add_argument("--annual-kwh", type=float, default=350000, help="Annual consumption kWh")
    parser.add_argument("--avg-spread", type=float, default=0.10, help="Tariff avg spread $/kWh")
    parser.add_argument("--cost-per-kwh", type=float, default=300, help="BESS cost $/kWh")
    parser.add_argument("--cost-per-kw", type=float, default=200, help="BESS cost $/kW")
    parser.add_argument("--cycle-life", type=float, default=6000, help="Battery cycle life")
    parser.add_argument("--degradation-pct", type=float, default=2.0, help="Annual degradation %%")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    params = {
        "rte": 0.90,
        "dod_max": 0.90,
        "cycle_life": args.cycle_life,
        "cost_per_kwh": args.cost_per_kwh,
        "cost_per_kw": args.cost_per_kw,
        "degradation_annual_pct": args.degradation_pct / 100.0,
        "project_life_years": 20,
        "discount_rate": 0.08,
    }
    tariff = {
        "avg_spread_usd_kwh": args.avg_spread,
        "demand_charge_per_kw": 0,
    }

    scenarios = sweep_bess_scenarios(
        peak_load_kw=args.peak_kw,
        annual_consumption_kwh=args.annual_kwh,
        params=params,
        tariff=tariff,
    )

    print(f"=== BESS Sizing for {args.llc} ===")
    print(f"Swept {len(scenarios)} scenarios (3 durations × 3 power ratings)")
    print()

    # Print top 3
    for i, s in enumerate(scenarios[:3]):
        print(f"  #{i+1}: {s['power_kw']}kW × {s['duration_hours']}h = {s['energy_kwh']}kWh")
        print(f"       Capex: ${s['capex_usd']:,.0f} | NPV: ${s['npv_usd']:,.0f} | "
              f"Payback: {'n/a' if s['payback_years'] is None else str(s['payback_years']) + 'yr'}"
              f" | Life: {s['effective_life_years']}yr")

    if args.dry_run:
        print("\n[DRY RUN] No scenarios saved")
        return

    # Save all scenarios to bess_scenarios
    saved = 0
    for s in scenarios:
        inputs = {
            "peak_kw": args.peak_kw,
            "annual_kwh": args.annual_kwh,
            "params": params,
            "tariff": tariff,
        }
        outputs = {
            "power_kw": s["power_kw"],
            "energy_kwh": s["energy_kwh"],
            "duration_hours": s["duration_hours"],
            "capex_usd": s["capex_usd"],
            "annual_revenue_usd": s["annual_revenue_usd"],
            "npv_usd": s["npv_usd"],
            "payback_years": s["payback_years"],
            "effective_life_years": s["effective_life_years"],
            "cumulative_throughput_mwh": s["cumulative_throughput_mwh"],
            "degradation_annual_pct": s["degradation_annual_pct"],
        }
        with get_connection("office_manager") as conn:
            conn.execute(
                """INSERT INTO bess_scenarios (project_co, name, inputs, outputs)
                   VALUES (?, ?, ?, ?)""",
                (
                    args.llc,
                    f"{s['power_kw']}kW-{s['duration_hours']}h",
                    # allow_nan=False: Infinity/NaN are not JSON and break every
                    # reader of the stored document -- fail here instead.
                    json.dumps(inputs, default=str, allow_nan=False),
                    json.dumps(outputs, default=str, allow_nan=False),
                )
            )
        saved += 1

    print(f"\n[OK] Saved {saved} scenarios to bess_scenarios for {args.llc}")
    print("=== BESS Sizing Complete ===")


if __name__ == "__main__":
    main()