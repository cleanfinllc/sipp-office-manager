#!/usr/bin/env python3
"""
Sale-Leaseback Engine — F3.
Generates rent schedules with escalators, imputes interest/principal for finance leases (ASC 842).
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List


def rent_for_date(lease: Dict, as_of: date) -> float | None:
    """Monthly rent contractually due in the month containing ``as_of``.

    One definition shared by the reserve requirement, the cash-payment seed and
    (by construction) the lease schedule: ``rent_steps`` consumed in order from
    ``start_date``, else ``base_rent_monthly`` with the annual escalator exactly
    as :func:`generate_slb_schedule` applies it.

    Boundaries: before ``start_date`` the first step applies; after the last
    step the LAST step applies (the requirement never silently shrinks). Returns
    None when the lease carries no rent figure at all.
    """
    start = lease.get("start_date")
    if isinstance(start, str):
        start = date.fromisoformat(start)
    steps = lease.get("rent_steps")
    idx = None
    if start is not None:
        idx = (as_of.year - start.year) * 12 + (as_of.month - start.month)
    if steps and idx is not None:
        remaining = max(idx, 0)
        last = None
        for step in steps:
            last = float(step.get("monthly_payment", 0))
            months = int(step.get("months", 0))
            if remaining < months:
                return round(last, 2)
            remaining -= months
        return None if last is None else round(last, 2)
    base = lease.get("base_rent_monthly")
    if base is None:
        return None
    rent = float(base)
    pct = float(lease.get("rent_escalator_pct") or 0)
    if idx is not None and idx > 0 and pct > 0:
        anniv = lease.get("escalator_anniversary")
        anniv_month = int(anniv[:2]) if anniv else start.month
        for period in range(2, idx + 2):
            due = _add_months(start, period - 1)
            if due.month == anniv_month:
                rent *= (1 + pct / 100.0)
    return round(rent, 2)


def generate_slb_schedule(
    slb_id: int,
    base_rent: float,
    term_months: int,
    start_date: date,
    rent_escalator_pct: float = 0,
    escalator_anniversary: str = None,
    lease_type: str = "operating",
    implicit_rate_pct: float = 0,
    rent_steps: List[Dict] = None,
) -> List[Dict]:
    """
    Generate a sale-leaseback rent schedule.

    Two rent models are supported:
      * Explicit steps (`rent_steps`): a list of {months, monthly_payment}
        consumed in order — the exact stepped-rent shape of executed leases.
        `term_months`/`base_rent`/escalator args are ignored when present.
      * Base rent + annual escalator: the original parametric model.

    Args:
        slb_id: sale_leasebacks.slb_id
        base_rent: monthly rent amount (escalator model)
        term_months: total lease term (escalator model)
        start_date: first rent due date
        rent_escalator_pct: annual % increase (e.g. 2.0 for 2%)
        escalator_anniversary: MM-DD when escalation applies (default: start_date anniversary)
        lease_type: 'operating' or 'finance' (ASC 842)
        implicit_rate_pct: discount rate for finance lease imputation
        rent_steps: optional explicit step schedule (overrides escalator model)

    Returns:
        List of dicts matching slb_schedule columns.
    """
    def _components(rent_due: float):
        # Finance leases impute interest/principal; operating leases don't.
        if lease_type == "finance" and implicit_rate_pct > 0:
            interest = round(rent_due * (implicit_rate_pct / 100.0 / 12.0), 2)
            return interest, round(rent_due - interest, 2)
        return 0.0, 0.0

    schedule = []

    if rent_steps:
        period = 0
        for step in rent_steps:
            months = int(step.get("months", 0))
            rent_due = round(float(step.get("monthly_payment", 0)), 2)
            for _ in range(months):
                period += 1
                interest_component, principal_component = _components(rent_due)
                schedule.append({
                    "slb_id": slb_id,
                    "period_no": period,
                    "due_date": _add_months(start_date, period - 1),
                    "rent_due": rent_due,
                    "interest_component": interest_component,
                    "principal_component": principal_component,
                    "paid": False,
                    "paid_date": None,
                })
        return schedule

    current_rent = base_rent
    anniversary_month = start_date.month if not escalator_anniversary else int(escalator_anniversary[:2])

    for period in range(1, term_months + 1):
        due_date = _add_months(start_date, period - 1)

        # Apply annual escalator on anniversary month
        if period > 1 and due_date.month == anniversary_month and rent_escalator_pct > 0:
            current_rent *= (1 + rent_escalator_pct / 100.0)

        rent_due = round(current_rent, 2)
        interest_component, principal_component = _components(rent_due)

        schedule.append({
            "slb_id": slb_id,
            "period_no": period,
            "due_date": due_date,
            "rent_due": rent_due,
            "interest_component": interest_component,
            "principal_component": principal_component,
            "paid": False,
            "paid_date": None,
        })

    return schedule


def classify_lease_asc842(slb: Dict) -> str:
    """
    Classify a lease as 'operating' or 'finance' under ASC 842.
    
    Criteria for finance lease (any one sufficient):
    1. Transfer of ownership at end of term
    2. Purchase option reasonably certain to be exercised
    3. Lease term >= major part of asset's economic life (>= 75%)
    4. Present value of lease payments >= substantially all of fair value (>= 90%)
    5. Asset is specialized
    
    For solar sale-leasebacks, most are operating leases where the lessor
    retains the ITC. This is a simplified classification.
    """
    end_option = slb.get("end_of_term_option", "")
    
    # Fixed purchase at nominal price → finance lease
    if end_option == "fixed_purchase":
        return "finance"
    
    # Return or FMV purchase → typically operating
    if end_option in ("return", "renew", "fmv_purchase"):
        return "operating"
    
    # Default to whatever is specified
    return slb.get("lease_type", "operating")


def compute_total_lease_obligation(
    base_rent: float,
    term_months: int,
    rent_escalator_pct: float = 0,
    discount_rate_pct: float = 0,
) -> Dict:
    """
    Compute total lease obligation (undiscounted and present value).
    """
    total_nominal = 0
    current_rent = base_rent

    for year in range(1, (term_months // 12) + 2):
        months_this_year = min(12, term_months - (year - 1) * 12)
        if months_this_year <= 0:
            break
        if year > 1 and rent_escalator_pct > 0:
            current_rent *= (1 + rent_escalator_pct / 100.0)
        total_nominal += current_rent * months_this_year

    # Present value
    if discount_rate_pct > 0:
        monthly_rate = discount_rate_pct / 100.0 / 12.0
        pv = 0
        current_rent = base_rent
        for period in range(1, term_months + 1):
            if period > 1 and (period - 1) % 12 == 0 and rent_escalator_pct > 0:
                current_rent *= (1 + rent_escalator_pct / 100.0)
            pv += current_rent / (1 + monthly_rate) ** period
    else:
        pv = total_nominal

    return {
        "total_nominal": round(total_nominal, 2),
        "present_value": round(pv, 2),
        "monthly_rent_final": round(current_rent, 2),
    }


def _add_months(d: date, months: int) -> date:
    """Add N months to a date."""
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, _days_in_month(year, month))
    return date(year, month, day)


def _days_in_month(year: int, month: int) -> int:
    if month == 2:
        return 29 if (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0) else 28
    return [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]