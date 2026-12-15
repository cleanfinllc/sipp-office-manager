#!/usr/bin/env python3
"""
DSCR / Covenant Compliance Engine — F4.
Computes DSCR = CFADS / (Debt Service + Lease Rent), checks covenants, flags breaches.

Unknown is not zero (D5): every function returns None / a named state rather
than 0.00, infinity or PASS when an input is missing.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, Iterable, List, Optional, Tuple

from core.finance.period import month_end, trailing_months

# Distinct states, never a number. Zero scheduled debt service used to be
# DSCR = infinity, which read PASS; a lender pack must say it could not assess.
STATUS_NO_DEBT_SERVICE = "NO DEBT SERVICE SCHEDULED"
STATUS_UNKNOWN = "UNKNOWN"

# Months in the trailing window that matches a covenant's test frequency (Q4).
FREQ_MONTHS = {"monthly": 1, "quarterly": 3, "semi_annual": 6, "annual": 12}


def compute_dscr(cfads: Optional[float], debt_service: Optional[float],
                 lease_rent: Optional[float] = 0) -> Optional[float]:
    """
    DSCR = CFADS / Total Fixed Charges.
    Total Fixed Charges = debt P&I + sale-leaseback rent.

    Returns None when the ratio cannot be computed: any input unknown, or no
    scheduled debt service (D5 — unknown is not infinity, and infinity is not a
    pass).
    """
    if cfads is None or debt_service is None or lease_rent is None:
        return None
    total_ds = debt_service + lease_rent
    if total_ds <= 0:
        return None
    return cfads / total_ds


def compute_cfads(
    net_income: float,
    depreciation: float = 0,
    amortization: float = 0,
    reserve_contributions: float = 0,
    capex: float = 0,
) -> float:
    """
    Cash Flow Available for Debt Service.
    CFADS = Net Income + Non-cash charges - Reserve contributions - Capex.
    """
    return net_income + depreciation + amortization - reserve_contributions - capex


def compute_cfads_from_bank(balance_delta: float, debt_service_paid: float,
                           distributions: float = 0) -> float:
    """Cash-basis CFADS from an operating account that holds the whole project.

    CFADS is cash available BEFORE debt service, so debt service paid out of the
    account is added back to the period's balance change. Distributions are
    added back too where they occur — they reduce the balance without being a
    project expense.

    Why this exists: monthly_pnl is built from PPA invoices only. A project
    can price its PPA low and complete its economics with incentive income that
    sweeps in from a second account, so invoice-derived CFADS counted a
    fraction of the revenue against the FULL lease rent and reported a
    distress-level DSCR for a project whose bank balance was climbing every
    month. Cash-derived, the same project is comfortably above its covenant.

    Only valid where the account genuinely holds all project income and
    expenses; otherwise the delta means nothing. That is why it is opt-in per
    entity (entities.json `cfads_source`) rather than the default.
    """
    return balance_delta + debt_service_paid + distributions


def evaluate_covenant(metric_value: Optional[float], operator: str,
                      threshold: float) -> Optional[bool]:
    """
    Evaluate a covenant condition. True = PASS, False = FAIL, None = cannot tell
    (metric unknown). An unrecognised operator raises: it used to return True,
    so a typo in a covenant row silently made it always pass.
    operator: '>=', '>', '<=', '<'
    """
    ops = {
        ">=": lambda a, b: a >= b,
        ">":  lambda a, b: a > b,
        "<=": lambda a, b: a <= b,
        "<":  lambda a, b: a < b,
    }
    if operator not in ops:
        raise ValueError(f"unknown covenant operator {operator!r}")
    if metric_value is None:
        return None
    return ops[operator](metric_value, threshold)


def compute_period_dscr(rows: Iterable[Dict], end_year: int, end_month: int,
                        months: int, threshold: Optional[float] = None,
                        operator: str = ">=") -> Dict:
    """Binding DSCR over the trailing ``months`` ending at (end_year, end_month).

    ``rows`` are monthly records with ``period_year``, ``period_month``,
    ``cfads`` and ``debt_service`` (None = not measured). The ratio is
    sum(CFADS) / sum(debt service) — never an average of monthly ratios. If ANY
    month in the window is missing or unmeasured the result is INSUFFICIENT
    DATA: a partial window is not a covenant test.

    status: PASS | FAIL | NO COVENANT (threshold None) |
            NO DEBT SERVICE SCHEDULED | INSUFFICIENT DATA
    """
    window = trailing_months(end_year, end_month, months)
    by_month = {(r["period_year"], r["period_month"]): r for r in rows}
    missing = []
    cf_sum = ds_sum = 0.0
    for ym in window:
        r = by_month.get(ym)
        if r is None or r.get("cfads") is None or r.get("debt_service") is None:
            missing.append(f"{ym[0]}-{ym[1]:02d}")
            continue
        cf_sum += float(r["cfads"])
        ds_sum += float(r["debt_service"])
    out = {"months": months, "end": f"{end_year}-{end_month:02d}",
           "missing": missing, "cfads": None, "debt_service": None, "dscr": None}
    if missing:
        out["status"] = "INSUFFICIENT DATA"
        return out
    out["cfads"], out["debt_service"] = round(cf_sum, 2), round(ds_sum, 2)
    ratio = compute_dscr(cf_sum, ds_sum, 0)
    if ratio is None:
        out["status"] = STATUS_NO_DEBT_SERVICE
        return out
    out["dscr"] = round(ratio, 2)
    if threshold is None:
        out["status"] = "NO COVENANT"
    else:
        out["status"] = "PASS" if evaluate_covenant(ratio, operator, threshold) else "FAIL"
    return out


def compute_portfolio_dscr(
    results: List[Dict],
) -> Dict:
    """
    Aggregate DSCR across SPVs for portfolio-level view.
    Returns {total_cfads, total_debt_service, portfolio_dscr, spv_count,
    unknown_count, breach_count}. Entities whose month is unknown (cfads or debt
    service None) are left out of the totals and counted, never summed as zero.
    """
    known = [r for r in results
             if r.get("cfads") is not None and r.get("debt_service") is not None]
    total_cfads = sum(r["cfads"] for r in known)
    total_ds = sum(r["debt_service"] for r in known)
    breach_count = sum(1 for r in results if r.get("breach"))

    return {
        "total_cfads": round(total_cfads, 2),
        "total_debt_service": round(total_ds, 2),
        "portfolio_dscr": round(total_cfads / total_ds, 2) if total_ds > 0 else None,
        "spv_count": len(results),
        "unknown_count": len(results) - len(known),
        "breach_count": breach_count,
    }


def compute_monthly_dscr_for_llc(
    project_co: str,
    period_year: int,
    period_month: int,
    cfads: Optional[float],
    debt_service: Optional[float],
    lease_rent: Optional[float],
    covenants: List[Dict],
) -> Dict:
    """
    Compute DSCR for a single LLC/month and evaluate against covenants.
    Returns a dict suitable for insertion into dscr_results.

    ``status`` is None for a computed ratio, ``UNKNOWN`` when an input was not
    measured, ``NO DEBT SERVICE SCHEDULED`` when the month has no fixed charge.
    In both named states dscr is None and breach is None (not False).
    """
    dscr = compute_dscr(cfads, debt_service, lease_rent)
    if cfads is None or debt_service is None or lease_rent is None:
        status = STATUS_UNKNOWN
    elif dscr is None:
        status = STATUS_NO_DEBT_SERVICE
    else:
        status = None

    # Find the tightest covenant (minimum required DSCR). The measurement
    # frequency must be tracked for THAT covenant — taking the first covenant's
    # frequency while covenant_min takes the tightest threshold could downgrade
    # a genuine monthly breach to "Indicative" when frequencies differ (a mixed
    # monthly/annual portfolio).
    covenant_min = None
    measurement_freq = None
    breach = False

    for cov in covenants:
        if cov.get("metric") != "dscr":
            continue
        threshold = cov.get("threshold", 0)
        operator = cov.get("operator", ">=")

        if covenant_min is None or threshold > covenant_min:
            covenant_min = threshold
            measurement_freq = cov.get("measurement_freq") or "quarterly"

        # None (unknown ratio) is neither breach nor pass; ``status`` says so.
        if evaluate_covenant(dscr, operator, threshold) is False:
            breach = True

    # No covenant is NOT a floor of zero. Covenants hang off debt_instruments,
    # and an SPV financed by sale-leaseback has none — so covenant_min fell back
    # to 0.00, every DSCR >= 0 "passed", and the loop above never even ran.
    # Lakeside SD reported "OK" at DSCR 0.21: $1,044 of CFADS against $5,042 of
    # lease rent. Absence of a threshold is unassessed, not compliant.
    has_covenant = covenant_min is not None

    # Independent of any contract: below 1.0 the entity did not generate enough
    # cash to cover its own debt service. That is arithmetic, not a covenant
    # judgement, and it is worth surfacing even where no threshold is configured.
    under_1x = dscr is not None and dscr < 1.0

    if not has_covenant:
        measurement_freq = None
    # Q4: a monthly row is a "monthly indicator" for a covenant not tested
    # monthly — PASS and FAIL alike. One strong summer month must not read as
    # compliance with an annual test, any more than one weak month reads as a
    # breach. The binding verdict comes only from compute_period_dscr over the
    # trailing window matching the covenant's frequency.
    indicative = bool(has_covenant and measurement_freq != "monthly"
                      and dscr is not None)

    return {
        "project_co": project_co,
        "period_year": period_year,
        "period_month": period_month,
        "cfads": None if cfads is None else round(cfads, 2),
        "debt_service": (None if debt_service is None or lease_rent is None
                         else round(debt_service + lease_rent, 2)),
        "dscr": None if dscr is None else round(dscr, 2),
        "status": status,
        "covenant_min": round(covenant_min, 2) if has_covenant else None,
        "has_covenant": has_covenant,
        "under_1x": under_1x,
        "breach": None if status else breach,
        "measurement_freq": measurement_freq,
        "indicative": indicative,
    }


def pick_month_end_balance(rows: Iterable[Dict], year: int, month: int,
                           max_gap_days: int = 7) -> Optional[Tuple[float, date, str]]:
    """The balance read closest to the end of (year, month), or None.

    ``rows`` carry ``as_of_date`` (date), ``balance`` and ``account_number``.
    A read more than ``max_gap_days`` from month-end is not that month's
    balance (cash management reads on the 25th); a row with no ``as_of_date``
    is unknown, never assumed. Returns (balance, as_of_date, account_number).
    """
    target = month_end(year, month)
    best = None
    for r in rows:
        d, bal = r.get("as_of_date"), r.get("balance")
        if d is None or bal is None:
            continue
        gap = abs((d - target).days)
        if gap > max_gap_days:
            continue
        if best is None or gap < best[0]:
            best = (gap, float(bal), d, r.get("account_number"))
    return None if best is None else (best[1], best[2], best[3])
