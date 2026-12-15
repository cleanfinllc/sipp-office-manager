"""D1 — PPA Rate Engine: resolve the effective rate for an LLC/billing period."""
from __future__ import annotations

import json
from datetime import date


def resolve_rate(
    project_co: str,
    period: date | str,
    kwh_by_interval: list[dict] | None = None,
    conn=None,
) -> dict:
    """Return effective rate details for a given LLC and billing period.

    Args:
        project_co: LLC / SPV name
        period: billing period (date object or "YYYY-MM" string)
        kwh_by_interval: optional [{hour, kwh}] for TOU bucketing
        conn: db connection (if None, caller must query externally)

    Returns:
        dict with keys: structure, effective_rate, line_items, total_kwh, total_usd
    """
    if isinstance(period, str):
        year, month = int(period[:4]), int(period[5:7])
        period_date = date(year, month, 1)
    else:
        period_date = period

    if conn is None:
        return {"structure": "flat", "effective_rate": 0, "line_items": [], "total_kwh": 0, "total_usd": 0}

    # Fetch applicable rate schedule (most recent effective_date <= period)
    row = conn.execute(
        """SELECT * FROM ppa_rate_schedule
           WHERE project_co = %s AND effective_date <= %s
           ORDER BY effective_date DESC LIMIT 1""",
        (project_co, period_date),
    ).fetchone()

    if not row:
        # Fallback: try site_registry flat rate
        sr = conn.execute(
            "SELECT ppa_rate_per_kwh FROM site_registry WHERE project_co = %s LIMIT 1",
            (project_co,),
        ).fetchone()
        base = float(sr["ppa_rate_per_kwh"]) if sr and sr["ppa_rate_per_kwh"] else 0
        return {"structure": "flat", "effective_rate": base, "line_items": [],
                "total_kwh": 0, "total_usd": 0}

    structure = row["structure"]
    base_rate = float(row["base_rate_per_kwh"] or 0)
    escalator = float(row["escalator_pct"] or 0)
    anniversary = row["escalator_anniversary"]  # MM-DD
    floor_rate = float(row["floor_rate"]) if row["floor_rate"] is not None else None
    ceiling_rate = float(row["ceiling_rate"]) if row["ceiling_rate"] is not None else None

    # Compute years since effective date for escalator
    effective = row["effective_date"]
    years_elapsed = (period_date.year - effective.year)
    if anniversary:
        anniv_month, anniv_day = int(anniversary[:2]), int(anniversary[3:5])
        anniv_date = date(period_date.year, anniv_month, anniv_day)
        if period_date < anniv_date:
            years_elapsed = max(0, years_elapsed - 1)

    # Apply escalator
    escalated_rate = base_rate * ((1 + escalator / 100.0) ** years_elapsed)

    # Apply floor/ceiling
    if floor_rate is not None and escalated_rate < floor_rate:
        escalated_rate = floor_rate
    if ceiling_rate is not None and escalated_rate > ceiling_rate:
        escalated_rate = ceiling_rate

    if structure == "flat":
        return {
            "structure": "flat",
            "effective_rate": round(escalated_rate, 6),
            "base_rate": base_rate,
            "escalator_applied": round(escalated_rate - base_rate, 6),
            "line_items": [],
            "total_kwh": 0,
            "total_usd": 0,
        }

    elif structure == "tiered":
        tiers = row["tiers"] if isinstance(row["tiers"], list) else json.loads(row["tiers"] or "[]")
        return {
            "structure": "tiered",
            "effective_rate": round(escalated_rate, 6),
            "tiers": tiers,
            "line_items": [],
            "total_kwh": 0,
            "total_usd": 0,
        }

    elif structure == "tou":
        tou_periods = row["tou_periods"] if isinstance(row["tou_periods"], list) else json.loads(row["tou_periods"] or "[]")
        return {
            "structure": "tou",
            "effective_rate": round(escalated_rate, 6),
            "tou_periods": tou_periods,
            "line_items": [],
            "total_kwh": 0,
            "total_usd": 0,
        }

    elif structure == "demand":
        demand_charge = float(row["demand_charge_per_kw"] or 0)
        return {
            "structure": "demand",
            "effective_rate": round(escalated_rate, 6),
            "demand_charge_per_kw": demand_charge,
            "line_items": [],
            "total_kwh": 0,
            "total_usd": 0,
        }

    return {"structure": structure, "effective_rate": round(escalated_rate, 6),
            "line_items": [], "total_kwh": 0, "total_usd": 0}


def compute_bill(rate_info: dict, total_kwh: float, peak_kw: float = 0) -> dict:
    """Compute a PPA bill given rate info and production data."""
    structure = rate_info.get("structure", "flat")
    eff_rate = rate_info.get("effective_rate", 0)

    if structure == "flat":
        energy_charge = total_kwh * eff_rate
        return {"energy_charge": round(energy_charge, 2), "total_kwh": total_kwh,
                "effective_rate": eff_rate, "demand_charge": 0, "total_usd": round(energy_charge, 2)}

    elif structure == "tiered":
        tiers = rate_info.get("tiers", [])
        energy_charge = 0
        remaining = total_kwh
        for tier in tiers:
            up_to = float(tier.get("up_to_kwh", float("inf")))
            tier_rate = float(tier.get("rate_per_kwh", eff_rate))
            kwh_in_tier = min(remaining, up_to)
            energy_charge += kwh_in_tier * tier_rate
            remaining -= kwh_in_tier
            if remaining <= 0:
                break
        if remaining > 0:
            energy_charge += remaining * eff_rate
        return {"energy_charge": round(energy_charge, 2), "total_kwh": total_kwh,
                "effective_rate": round(energy_charge / total_kwh, 6) if total_kwh else 0,
                "demand_charge": 0, "total_usd": round(energy_charge, 2)}

    elif structure == "tou":
        # Simplified: use effective rate as average
        energy_charge = total_kwh * eff_rate
        return {"energy_charge": round(energy_charge, 2), "total_kwh": total_kwh,
                "effective_rate": eff_rate, "demand_charge": 0, "total_usd": round(energy_charge, 2)}

    elif structure == "demand":
        energy_charge = total_kwh * eff_rate
        demand_charge = peak_kw * rate_info.get("demand_charge_per_kw", 0)
        return {"energy_charge": round(energy_charge, 2), "total_kwh": total_kwh,
                "effective_rate": eff_rate, "demand_charge": round(demand_charge, 2),
                "total_usd": round(energy_charge + demand_charge, 2)}

    return {"energy_charge": round(total_kwh * eff_rate, 2), "total_kwh": total_kwh,
            "effective_rate": eff_rate, "total_usd": round(total_kwh * eff_rate, 2)}
