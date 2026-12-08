"""B2 — EMS Dispatch Optimization: tariff-aware charge/discharge recommendations."""
from __future__ import annotations

import json
from datetime import datetime, timedelta


def compute_dispatch(
    storage_id: int,
    tariff: dict,
    soc_pct: float,
    capacity_kwh: float,
    max_kw: float,
    rte: float = 0.90,
    forecast_pv_kwh: list | None = None,
    forecast_load_kwh: list | None = None,
    market_prices: list | None = None,
) -> list[dict]:
    """Generate 24-hour dispatch recommendations (hourly intervals).

    Args:
        storage_id: BESS unit ID
        tariff: tariff_schedule row with tou_periods
        soc_pct: current state of charge
        capacity_kwh: total energy capacity
        max_kw: max power rating
        rte: round-trip efficiency
        forecast_pv_kwh: 24-hour PV forecast
        forecast_load_kwh: 24-hour load forecast
        market_prices: 24-hour LMP forecast [$/MWh]

    Returns:
        list of {interval_start, action, target_soc_pct, est_value_usd, value_stack}
    """
    recommendations = []
    current_soc = soc_pct
    tou_periods = tariff.get("tou_periods", [])
    if isinstance(tou_periods, str):
        tou_periods = json.loads(tou_periods)
    demand_charge = float(tariff.get("demand_charge_per_kw", 0))
    export_rate = float(tariff.get("export_rate_per_kwh", 0))

    now = datetime.utcnow()
    for h in range(24):
        interval = now + timedelta(hours=h)
        hour = interval.hour

        # Find TOU rate for this hour
        rate = 0.0
        for period in tou_periods:
            start_h = int(period.get("start_h", 0))
            end_h = int(period.get("end_h", 24))
            if start_h <= hour < end_h:
                rate = float(period.get("rate_per_kwh", 0))
                break

        # Use market price if available
        lmp = 0.0
        if market_prices and h < len(market_prices):
            lmp = float(market_prices[h]) / 1000.0  # $/MWh → $/kWh

        effective_price = max(rate, lmp)

        # Determine net load
        pv = float(forecast_pv_kwh[h]) if forecast_pv_kwh and h < len(forecast_pv_kwh) else 0
        load = float(forecast_load_kwh[h]) if forecast_load_kwh and h < len(forecast_load_kwh) else 0
        net_load = load - pv  # positive = consuming, negative = exporting

        # Decision logic: charge when price is low / excess PV, discharge when price is high / net load
        available_kwh = capacity_kwh * current_soc / 100.0
        room_kwh = capacity_kwh * (100.0 - current_soc) / 100.0

        if effective_price <= export_rate and net_load < 0 and room_kwh > 0:
            # Charge from excess PV
            charge_kwh = min(-net_load, room_kwh, max_kw)
            target_soc = current_soc + (charge_kwh / capacity_kwh * 100)
            value = charge_kwh * export_rate  # avoided curtailment value
            recommendations.append({
                "storage_id": storage_id,
                "interval_start": interval.isoformat(),
                "action": "charge",
                "target_soc_pct": round(min(target_soc, 100), 1),
                "est_value_usd": round(value, 2),
                "value_stack": {"self_consumption": round(value, 2)},
            })
            current_soc = min(target_soc, 100)

        elif effective_price > export_rate * 1.5 and net_load > 0 and available_kwh > 0:
            # Discharge to offset high-cost load
            discharge_kwh = min(net_load, available_kwh * rte, max_kw)
            target_soc = current_soc - (discharge_kwh / (capacity_kwh * rte) * 100)
            value = discharge_kwh * effective_price
            demand_savings = discharge_kwh / max(1, load) * demand_charge * max_kw / 1000
            recommendations.append({
                "storage_id": storage_id,
                "interval_start": interval.isoformat(),
                "action": "discharge",
                "target_soc_pct": round(max(target_soc, 10), 1),
                "est_value_usd": round(value + demand_savings, 2),
                "value_stack": {
                    "arbitrage": round(value, 2),
                    "demand_charge": round(demand_savings, 2),
                },
            })
            current_soc = max(target_soc, 10)

        else:
            # Hold
            recommendations.append({
                "storage_id": storage_id,
                "interval_start": interval.isoformat(),
                "action": "hold",
                "target_soc_pct": round(current_soc, 1),
                "est_value_usd": 0,
                "value_stack": {},
            })

    return recommendations


def compute_pm_schedule(project_co: str, tasks: list[dict], start_date=None) -> list[dict]:
    """C4: Generate PM schedule entries for a site."""
    from datetime import date
    if start_date is None:
        start_date = date.today()

    freq_map = {"monthly": 1, "quarterly": 3, "semiannual": 6, "annual": 12}
    results = []

    for task in tasks:
        freq = task.get("frequency", "quarterly")
        months = freq_map.get(freq, 3)
        next_due = start_date
        # Generate 12 months of schedule
        for _ in range(12 // months):
            results.append({
                "project_co": project_co,
                "task_name": task["task_name"],
                "frequency": freq,
                "next_due": next_due.isoformat(),
                "assigned_to": task.get("assigned_to", ""),
            })
            # Advance
            y, m = next_due.year, next_due.month + months
            while m > 12:
                m -= 12
                y += 1
            next_due = date(y, m, next_due.day)

    return results
