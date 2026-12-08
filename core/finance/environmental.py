"""G2 — Environmental Asset & Tax Tracker (REC/SREC/ITC/MACRS)."""
from __future__ import annotations


MACRS_5YR = [20.00, 32.00, 19.20, 11.52, 11.52, 5.76]  # %
MACRS_7YR = [14.29, 24.49, 17.49, 12.49, 8.93, 8.92, 8.93, 4.46]


def compute_macrs_schedule(basis: float, macrs_class: int = 5) -> list[dict]:
    """Generate MACRS depreciation schedule."""
    rates = MACRS_5YR if macrs_class == 5 else MACRS_7YR
    schedule = []
    accumulated = 0.0
    for i, rate in enumerate(rates):
        expense = basis * rate / 100.0
        accumulated += expense
        schedule.append({
            "year": i + 1,
            "rate_pct": rate,
            "dep_expense": round(expense, 2),
            "accumulated": round(accumulated, 2),
            "remaining_basis": round(basis - accumulated, 2),
        })
    return schedule


def compute_itc(capex: float, credit_pct: float = 30.0) -> dict:
    """Compute Investment Tax Credit."""
    credit_amount = capex * credit_pct / 100.0
    return {
        "capex": capex,
        "credit_pct": credit_pct,
        "credit_amount": round(credit_amount, 2),
        "reduced_basis": round(capex - credit_amount * 0.5, 2),  # 50% basis reduction for ITC
    }


def estimate_rec_revenue(annual_mwh: float, rec_price_per_mwh: float, srec_price: float = 0) -> dict:
    """Estimate annual REC/SREC revenue."""
    rec_revenue = annual_mwh * rec_price_per_mwh
    srec_revenue = annual_mwh * srec_price
    return {
        "annual_mwh": annual_mwh,
        "rec_price_per_mwh": rec_price_per_mwh,
        "rec_revenue": round(rec_revenue, 2),
        "srec_revenue": round(srec_revenue, 2),
        "total_env_revenue": round(rec_revenue + srec_revenue, 2),
    }
