#!/usr/bin/env python3
"""
Amortization Engine — generates debt_schedule from debt_instruments.
Supports: level (standard amortizing), bullet (interest-only + balloon), sculpted (DSCR-based).
"""

from __future__ import annotations

from datetime import date
from typing import List, Dict


def monthly_rate(annual_pct: float) -> float:
    """Convert annual % rate to monthly decimal rate."""
    return annual_pct / 100.0 / 12.0


def level_payment(principal: float, monthly_rate: float, n_months: int) -> float:
    """
    Standard level-payment amortization (P&I constant each period).
    Returns the monthly payment amount.
    """
    if monthly_rate == 0:
        return principal / n_months
    return principal * (monthly_rate * (1 + monthly_rate) ** n_months) / ((1 + monthly_rate) ** n_months - 1)


def generate_level_schedule(
    instrument_id: int,
    original_principal: float,
    annual_rate_pct: float,
    term_months: int,
    first_payment_date: date,
    balloon_amount: float = 0,
) -> List[Dict]:
    """
    Generate a level-payment amortization schedule.
    Returns list of dicts matching debt_schedule columns.
    """
    r = monthly_rate(annual_rate_pct)
    n = term_months
    pmt = level_payment(original_principal, r, n)

    schedule = []
    balance = original_principal

    for period in range(1, n + 1):
        interest_due = balance * r
        # Last period: include balloon
        if period == n and balloon_amount > 0:
            principal_due = balance  # pay off remaining
            total_ds = principal_due + interest_due
        elif period == n:
            principal_due = balance
            total_ds = principal_due + interest_due
        else:
            principal_due = pmt - interest_due
            total_ds = pmt

        # Ensure no negative principal
        principal_due = max(0, principal_due)
        
        due_date = _add_months(first_payment_date, period - 1)
        closing = max(0, balance - principal_due)

        schedule.append({
            "instrument_id": instrument_id,
            "period_no": period,
            "due_date": due_date,
            "opening_balance": round(balance, 2),
            "principal_due": round(principal_due, 2),
            "interest_due": round(interest_due, 2),
            "total_debt_service": round(total_ds, 2),
            "closing_balance": round(closing, 2),
            "paid": False,
            "paid_date": None,
        })
        balance = closing

    return schedule


def generate_bullet_schedule(
    instrument_id: int,
    original_principal: float,
    annual_rate_pct: float,
    term_months: int,
    first_payment_date: date,
    balloon_amount: float = 0,
) -> List[Dict]:
    """
    Interest-only schedule with balloon at maturity.
    """
    r = monthly_rate(annual_rate_pct)
    schedule = []
    balance = original_principal

    for period in range(1, term_months + 1):
        interest_due = balance * r
        due_date = _add_months(first_payment_date, period - 1)

        if period == term_months:
            principal_due = balance
        else:
            principal_due = 0.0

        total_ds = principal_due + interest_due
        closing = max(0, balance - principal_due)

        schedule.append({
            "instrument_id": instrument_id,
            "period_no": period,
            "due_date": due_date,
            "opening_balance": round(balance, 2),
            "principal_due": round(principal_due, 2),
            "interest_due": round(interest_due, 2),
            "total_debt_service": round(total_ds, 2),
            "closing_balance": round(closing, 2),
            "paid": False,
            "paid_date": None,
        })
        balance = closing

    return schedule


def generate_sculpted_schedule(
    instrument_id: int,
    original_principal: float,
    annual_rate_pct: float,
    term_months: int,
    first_payment_date: date,
    cfads_vector: List[float],
) -> List[Dict]:
    """
    Sculpted debt service — each period's total debt service is proportional 
    to available cash flow (CFADS). Targets DSCR ~1.2x by default.
    Principal is sculpted so that DS = CFADS / target_dscr.
    """
    r = monthly_rate(annual_rate_pct)
    schedule = []
    balance = original_principal
    target_dscr = 1.2

    for period in range(1, term_months + 1):
        interest_due = balance * r
        due_date = _add_months(first_payment_date, period - 1)

        # Sculpt: total DS = min(CFADS / target_dscr, interest + remaining balance)
        cfads = cfads_vector[period - 1] if period - 1 < len(cfads_vector) else 0
        sculpted_ds = cfads / target_dscr if target_dscr > 0 else interest_due

        # Cannot pay less than interest or more than remaining balance + interest
        total_ds = max(interest_due, min(sculpted_ds, balance + interest_due))
        principal_due = total_ds - interest_due
        principal_due = min(principal_due, balance)
        closing = max(0, balance - principal_due)

        schedule.append({
            "instrument_id": instrument_id,
            "period_no": period,
            "due_date": due_date,
            "opening_balance": round(balance, 2),
            "principal_due": round(principal_due, 2),
            "interest_due": round(interest_due, 2),
            "total_debt_service": round(total_ds, 2),
            "closing_balance": round(closing, 2),
            "paid": False,
            "paid_date": None,
        })
        balance = closing

    return schedule


def generate_schedule(instrument: Dict) -> List[Dict]:
    """
    Dispatch to the right schedule generator based on amort_method.
    instrument dict should have: instrument_id, original_principal, annual_rate_pct,
    term_months, first_payment_date, amort_method, balloon_amount.
    """
    method = instrument.get("amort_method", "level")
    kwargs = {
        "instrument_id": instrument["instrument_id"],
        "original_principal": instrument["original_principal"],
        "annual_rate_pct": instrument.get("annual_rate_pct", 0),
        "term_months": instrument["term_months"],
        "first_payment_date": instrument.get("first_payment_date") or date.today(),
    }

    if method == "bullet":
        kwargs["balloon_amount"] = instrument.get("balloon_amount", 0)
        return generate_bullet_schedule(**kwargs)
    elif method == "sculpted":
        # Sculpted requires a CFADS vector — use placeholder if not provided
        cfads = instrument.get("cfads_vector", [instrument["original_principal"] * 0.01] * instrument["term_months"])
        return generate_sculpted_schedule(**kwargs, cfads_vector=cfads)
    else:  # level (default)
        kwargs["balloon_amount"] = instrument.get("balloon_amount", 0)
        return generate_level_schedule(**kwargs)


def _add_months(d: date, months: int) -> date:
    """Add N months to a date."""
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, _days_in_month(year, month))
    return date(year, month, day)


def _days_in_month(year: int, month: int) -> int:
    """Return number of days in a given month."""
    if month == 2:
        return 29 if (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0) else 28
    return [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]