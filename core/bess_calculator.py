"""B3 — BESS Sizing Calculator: sweep power/energy ratings, model degradation,
compute revenue for each scenario, and rank by NPV."""
from __future__ import annotations

from typing import List


def size_bess(
    peak_load_kw: float,
    annual_consumption_kwh: float,
    params: dict | None = None,
    pv_profile_kwh: list | None = None,
    tariff: dict | None = None,
) -> dict:
    """Return recommended BESS power/energy sizing (backward-compat single result)."""
    scenarios = sweep_bess_scenarios(
        peak_load_kw=peak_load_kw,
        annual_consumption_kwh=annual_consumption_kwh,
        params=params,
        tariff=tariff,
    )
    return scenarios[0] if scenarios else {"error": "no valid scenario"}


def sweep_bess_scenarios(
    peak_load_kw: float,
    annual_consumption_kwh: float,
    params: dict | None = None,
    tariff: dict | None = None,
    duration_hours_list: list[float] | None = None,
    power_fractions: list[float] | None = None,
) -> List[dict]:
    """
    Sweep BESS power/energy ratings and compute economics for each scenario.

    Args:
        peak_load_kw: Site peak load in kW.
        annual_consumption_kwh: Annual energy consumption.
        params: BESS parameters (rte, dod_max, cycle_life, cost_per_kwh, cost_per_kw, etc.)
        tariff: Tariff info {avg_spread_usd_kwh, demand_charge_per_kw, ...}
        duration_hours_list: Storage durations to sweep [1, 2, 4].
        power_fractions: Fraction of peak load for power rating [0.25, 0.5, 0.75].

    Returns:
        List of scenario dicts sorted by NPV (best first).

    ``annual_consumption_kwh`` bounds the energy a battery can usefully shift
    in a year: a site that uses 350 MWh cannot arbitrage 800 MWh. It used to be
    accepted and ignored (``--annual-kwh`` did nothing). ``None`` means
    unbounded; a non-positive value yields no scenario (nothing to shift).
    ``payback_years`` is ``None`` -- never ``inf`` -- when there is no revenue:
    ``float("inf")`` serialises as the non-JSON token ``Infinity``.
    """
    params = params or {}
    tariff = tariff or {}

    rte = params.get("rte", 0.90)
    dod_max = params.get("dod_max", 0.90)
    cycle_life = params.get("cycle_life", 6000)
    cost_per_kwh = params.get("cost_per_kwh", 300)
    cost_per_kw = params.get("cost_per_kw", 200)
    discount_rate = params.get("discount_rate", 0.08)
    degradation_annual_pct = params.get("degradation_annual_pct", 0.02)
    project_life_years = params.get("project_life_years", 20)
    avg_spread = tariff.get("avg_spread_usd_kwh", 0.10)
    demand_charge_per_kw = tariff.get("demand_charge_per_kw", 0)

    durations = duration_hours_list or [1.0, 2.0, 4.0]
    fractions = power_fractions or [0.25, 0.5, 0.75]

    scenarios = []
    for frac in fractions:
        for hours in durations:
            power_kw = round(peak_load_kw * frac, 1)
            energy_kwh = round(power_kw * hours, 1)
            usable_kwh = energy_kwh * dod_max * rte

            if usable_kwh <= 0:
                continue

            # Annual throughput: one full cycle a day, capped by what the site
            # actually consumes in a year.
            annual_cycles = 365
            annual_throughput_kwh = usable_kwh * annual_cycles
            if annual_consumption_kwh is not None:
                annual_throughput_kwh = min(annual_throughput_kwh,
                                            max(float(annual_consumption_kwh), 0.0))
            annual_throughput_mwh = annual_throughput_kwh / 1000
            if annual_throughput_mwh <= 0:
                continue

            # Capex
            capex = energy_kwh * cost_per_kwh + power_kw * cost_per_kw

            # Annual revenue (arbitrage + demand charge reduction)
            annual_arbitrage = annual_throughput_mwh * 1000 * avg_spread
            annual_demand_savings = power_kw * demand_charge_per_kw * 12
            annual_revenue = annual_arbitrage + annual_demand_savings

            # Degradation model: revenue declines each year by degradation_annual_pct
            # NPV of revenue stream over project life
            npv_revenue = 0.0
            cumulative_throughput_mwh = 0.0
            cumulative_degradation = 1.0
            yearly_details = []

            for yr in range(1, int(project_life_years) + 1):
                year_revenue = annual_revenue * cumulative_degradation
                year_throughput = annual_throughput_mwh * cumulative_degradation
                cumulative_throughput_mwh += year_throughput

                # Check if cumulative throughput exceeds cycle_life * usable_kwh
                max_throughput_mwh = (cycle_life * usable_kwh) / 1000
                if cumulative_throughput_mwh > max_throughput_mwh:
                    # Scale down this year's contribution
                    overage = cumulative_throughput_mwh - max_throughput_mwh
                    scale = max(0, (year_throughput - overage) / year_throughput) if year_throughput > 0 else 0
                    year_revenue *= scale
                    year_throughput *= scale

                discounted = year_revenue / ((1 + discount_rate) ** yr)
                npv_revenue += discounted
                yearly_details.append({
                    "year": yr,
                    "degradation_pct": round((1 - cumulative_degradation) * 100, 1),
                    "revenue_usd": round(year_revenue, 0),
                    "throughput_mwh": round(year_throughput, 1),
                })

                cumulative_degradation *= (1 - degradation_annual_pct)

                # Stop if throughput exhausted
                if cumulative_throughput_mwh >= max_throughput_mwh:
                    break

            effective_life_years = len(yearly_details)
            npv = npv_revenue - capex
            payback_years = capex / annual_revenue if annual_revenue > 0 else None

            scenarios.append({
                "power_kw": power_kw,
                "energy_kwh": energy_kwh,
                "duration_hours": hours,
                "usable_kwh": round(usable_kwh, 1),
                "rte": rte,
                "dod_max": dod_max,
                "capex_usd": round(capex, 0),
                "annual_revenue_usd": round(annual_revenue, 0),
                "npv_usd": round(npv, 0),
                "payback_years": round(payback_years, 1) if payback_years is not None else None,
                "effective_life_years": effective_life_years,
                "cumulative_throughput_mwh": round(cumulative_throughput_mwh, 1),
                "cycle_life": cycle_life,
                "degradation_annual_pct": degradation_annual_pct,
                "yearly_details": yearly_details,
            })

    # Sort by NPV descending (best economics first)
    scenarios.sort(key=lambda s: s["npv_usd"], reverse=True)
    return scenarios