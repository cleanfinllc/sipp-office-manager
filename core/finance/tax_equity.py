#!/usr/bin/env python3
"""
Tax Equity Partnership Flip Engine — F2.
Tracks investor/developer capital accounts, ITC/MACRS allocations, flip-date projection.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional


def partnership_year(partnership: Dict, calendar_year: int) -> Optional[int]:
    """Partnership year (1 = the year the system was placed in service) for a
    calendar year, or None when it cannot be derived or the year precedes it.

    The engine's ITC (year 1 only) and MACRS (years 1-6) are indexed by
    PARTNERSHIP year; the agent used to pass the calendar year, so ITC and MACRS
    were always 0. Anchored on ``placed_in_service_date`` only: the agreement
    date is not the date the tax benefits begin, and guessing it would put real
    ITC in the wrong year.
    """
    anchor = partnership.get("placed_in_service_date")
    if not anchor:
        return None
    anchor_year = anchor.year if isinstance(anchor, date) else int(str(anchor)[:4])
    n = calendar_year - anchor_year + 1
    return n if n >= 1 else None


def required_inputs_missing(partnership: Dict) -> List[str]:
    """Names of inputs an allocation cannot be computed without. Empty = ok.

    No defaults: a placeholder cash flow or basis written to te_allocations is
    indistinguishable from a real one.
    """
    missing = []
    for key in ("annual_cash_flow_estimate", "annual_tax_income_estimate"):
        if partnership.get(key) is None:
            missing.append(key)
    if not partnership.get("asset_basis"):
        missing.append("asset_basis")
    if not partnership.get("placed_in_service_date"):
        missing.append("placed_in_service_date")
    return missing


def compute_annual_allocations(
    partnership: Dict,
    annual_cash_flow: float,
    annual_tax_income: float,
    year: int,
) -> Dict:
    """
    Compute annual partner allocations for a partnership-flip structure.
    
    Pre-flip: Tax equity gets preferential cash + tax share.
    Post-flip: Sponsor gets majority share.
    
    Returns allocation dict for te_allocations.
    """
    pre_sponsor_pct = partnership.get("pre_flip_sponsor_pct", 5) / 100.0
    post_sponsor_pct = partnership.get("post_flip_sponsor_pct", 95) / 100.0
    flip_achieved = partnership.get("flip_achieved", False)
    itc_pct = partnership.get("itc_pct", 30) / 100.0
    basis = partnership.get("asset_basis", 0)

    # Use appropriate sharing percentages based on flip status
    sponsor_pct = post_sponsor_pct if flip_achieved else pre_sponsor_pct
    te_pct = 1.0 - sponsor_pct

    # Cash distributions
    cash_sponsor = annual_cash_flow * sponsor_pct
    cash_te = annual_cash_flow * te_pct

    # Tax income allocations
    tax_sponsor = annual_tax_income * sponsor_pct
    tax_te = annual_tax_income * te_pct

    # ITC allocation (year 1 only, typically goes to tax equity investor pre-flip)
    itc_total = basis * itc_pct if year == 1 else 0
    itc_allocated = itc_total * te_pct  # TE investor gets ITC allocation

    # MACRS depreciation (5-year accelerated for solar)
    macrs_rates = [0.20, 0.32, 0.192, 0.1152, 0.1152, 0.0576]
    macrs_idx = min(year - 1, len(macrs_rates) - 1)
    macrs_depreciation = basis * macrs_rates[macrs_idx] if year <= 6 else 0

    return {
        "partnership_id": partnership.get("partnership_id"),
        "period_year": year,
        "period_month": None,  # annual
        "cash_dist_sponsor": round(cash_sponsor, 2),
        "cash_dist_te": round(cash_te, 2),
        "tax_income_sponsor": round(tax_sponsor, 2),
        "tax_income_te": round(tax_te, 2),
        "itc_allocated": round(itc_allocated, 2),
        "macrs_depreciation": round(macrs_depreciation, 2),
    }


def compute_capital_account(
    partnership: Dict,
    allocations: List[Dict],
    te_investment: float,
    sponsor_investment: float,
    as_of_date: date,
) -> List[Dict]:
    """
    Track running capital accounts for both partners.
    Capital account = Initial contribution + allocations - distributions.
    
    Returns two dicts (sponsor, tax_equity) for te_capital_accounts.
    """
    # Running totals
    sponsor_balance = sponsor_investment
    te_balance = te_investment
    te_cumulative_cash = 0
    sponsor_cumulative_cash = 0

    results = []

    for alloc in sorted(allocations, key=lambda a: a.get("period_year", 0)):
        year = alloc.get("period_year", 0)
        # Tax income increases basis; distributions decrease it
        sponsor_balance += alloc.get("tax_income_sponsor", 0) - alloc.get("cash_dist_sponsor", 0)
        te_balance += alloc.get("tax_income_te", 0) - alloc.get("cash_dist_te", 0)
        
        # ITC and MACRS are tax benefits, not cash — they increase the TE investor's effective return
        te_cumulative_cash += alloc.get("cash_dist_te", 0)
        sponsor_cumulative_cash += alloc.get("cash_dist_sponsor", 0)

    # Compute cumulative after-tax IRR for TE investor
    # Simplified: IRR ≈ (cumulative_distributions / investment) ^ (1/years) - 1
    years = len(allocations) if allocations else 1
    te_irr = (te_cumulative_cash / te_investment) ** (1.0 / years) - 1 if te_investment > 0 else 0
    sponsor_irr = (sponsor_cumulative_cash / sponsor_investment) ** (1.0 / years) - 1 if sponsor_investment > 0 else 0

    target_flip_irr = partnership.get("target_flip_irr_pct", 8) / 100.0
    flip_achieved = te_irr >= target_flip_irr

    results.append({
        "partnership_id": partnership.get("partnership_id"),
        "as_of_date": as_of_date,
        "partner": "sponsor",
        "capital_balance": round(sponsor_balance, 2),
        "cumulative_after_tax_irr_pct": round(sponsor_irr * 100, 2),
        "flip_achieved": False,  # sponsor doesn't "flip"
    })
    results.append({
        "partnership_id": partnership.get("partnership_id"),
        "as_of_date": as_of_date,
        "partner": "tax_equity",
        "capital_balance": round(te_balance, 2),
        "cumulative_after_tax_irr_pct": round(te_irr * 100, 2),
        "flip_achieved": flip_achieved,
    })

    return results


def project_flip_date(
    partnership: Dict,
    allocations: List[Dict],
    te_investment: float,
    current_date: date,
) -> Optional[date]:
    """
    Project when the TE investor's IRR will reach the target flip IRR.
    Uses simple linear extrapolation from current trajectory.
    Returns projected flip date or None if already flipped.
    """
    target_irr = partnership.get("target_flip_irr_pct", 8) / 100.0
    
    if not allocations:
        return None

    # Check if already flipped
    latest = max(allocations, key=lambda a: a.get("period_year", 0))
    te_cash = sum(a.get("cash_dist_te", 0) for a in allocations)
    
    years_elapsed = len(allocations)
    if years_elapsed == 0 or te_investment == 0:
        return None

    current_irr = (te_cash / te_investment) ** (1.0 / years_elapsed) - 1

    if current_irr >= target_irr:
        return current_date  # already flipped

    # Linear projection: how many more years until target IRR
    if current_irr <= 0:
        return None  # negative returns — can't project

    # Extrapolate: solve for n where (1+current_irr)^n = target_irr * n * (investment/cash_flow)
    # Simplified: assume steady-state cash flows
    avg_annual_cf = te_cash / years_elapsed
    if avg_annual_cf <= 0:
        return None

    # Find n where cumulative IRR >= target
    cumulative = te_cash
    for n in range(1, 30):  # max 30 year projection
        cumulative += avg_annual_cf
        projected_irr = (cumulative / te_investment) ** (1.0 / (years_elapsed + n)) - 1
        if projected_irr >= target_irr:
            # Add n years to current date
            from datetime import timedelta
            approx_days = int(n * 365.25)
            return current_date + timedelta(days=approx_days)

    return None  # Won't reach target in 30 years