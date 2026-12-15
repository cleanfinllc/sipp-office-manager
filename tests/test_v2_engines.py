"""Unit tests for the v2 full-suite solar & storage engines (pure, no DB).

Covers the 10 capital-finance / billing / storage engines added on dev2.
These are pure-Python computations so they run without a database or network.
"""
from __future__ import annotations

from datetime import date

import pytest

from core.finance import amortization, dscr, tax_equity, leaseback, environmental, allocation
from core.billing import rate_engine, ems_dispatch
from core import bess_calculator


# ── F1: Amortization ─────────────────────────────────────────────────────────

def test_level_schedule_amortizes_to_zero():
    sched = amortization.generate_level_schedule(
        instrument_id=1, original_principal=120_000, annual_rate_pct=6.0,
        term_months=60, first_payment_date=date(2026, 1, 1))
    assert len(sched) == 60
    # Level P&I: every total_debt_service equal (within rounding)
    payments = {row["total_debt_service"] for row in sched[:-1]}
    assert max(payments) - min(payments) < 0.05
    # Fully amortized
    assert sched[-1]["closing_balance"] == 0
    # Interest declines, principal rises
    assert sched[0]["interest_due"] > sched[-1]["interest_due"]


def test_bullet_schedule_is_interest_only_with_balloon():
    sched = amortization.generate_bullet_schedule(
        instrument_id=2, original_principal=100_000, annual_rate_pct=5.0,
        term_months=12, first_payment_date=date(2026, 1, 1))
    assert all(r["principal_due"] == 0 for r in sched[:-1])
    assert sched[-1]["principal_due"] == 100_000
    assert sched[-1]["closing_balance"] == 0


def test_generate_schedule_dispatches_by_method():
    inst = {"instrument_id": 3, "original_principal": 50_000, "annual_rate_pct": 4.0,
            "term_months": 24, "first_payment_date": date(2026, 1, 1), "amort_method": "level"}
    assert len(amortization.generate_schedule(inst)) == 24
    inst["amort_method"] = "bullet"
    assert amortization.generate_schedule(inst)[0]["principal_due"] == 0


# ── F4: DSCR ─────────────────────────────────────────────────────────────────

def test_compute_dscr_basic():
    assert dscr.compute_dscr(cfads=200_000, debt_service=100_000) == pytest.approx(2.0)
    # lease rent is a fixed charge in the denominator
    assert dscr.compute_dscr(200_000, 80_000, lease_rent=20_000) == pytest.approx(2.0)
    # zero scheduled debt service is "cannot assess", never infinity (WS11-2)
    assert dscr.compute_dscr(100_000, 0) is None


def test_compute_cfads_addbacks():
    cfads = dscr.compute_cfads(net_income=100_000, depreciation=50_000,
                               reserve_contributions=10_000, capex=5_000)
    assert cfads == pytest.approx(135_000)


def test_evaluate_covenant_and_portfolio():
    assert dscr.evaluate_covenant(1.10, ">=", 1.20) is False
    assert dscr.evaluate_covenant(1.30, ">=", 1.20) is True
    port = dscr.compute_portfolio_dscr([
        {"project_co": "A", "cfads": 120, "debt_service": 100, "dscr": 1.2, "breach": False},
        {"project_co": "B", "cfads": 90, "debt_service": 100, "dscr": 0.9, "breach": True},
    ])
    assert port["breach_count"] == 1
    assert port["portfolio_dscr"] == pytest.approx(210 / 200)


# ── F2: Tax equity ───────────────────────────────────────────────────────────

def test_tax_equity_allocations_and_capital_account():
    partnership = {"partnership_id": 1, "pre_flip_sponsor_pct": 5, "post_flip_sponsor_pct": 95,
                   "itc_pct": 30, "target_flip_irr_pct": 8, "flip_achieved": False}
    alloc = tax_equity.compute_annual_allocations(partnership, annual_cash_flow=100_000,
                                                  annual_tax_income=40_000, year=2026)
    # pre-flip: TE takes the majority cash share
    assert alloc["cash_dist_te"] > alloc["cash_dist_sponsor"]

    accounts = tax_equity.compute_capital_account(
        partnership, [alloc], te_investment=1_000_000, sponsor_investment=100_000,
        as_of_date=date(2026, 12, 31))
    partners = {a["partner"] for a in accounts}
    assert partners == {"sponsor", "tax_equity"}


def test_project_flip_date_returns_none_without_allocations():
    partnership = {"target_flip_irr_pct": 8}
    assert tax_equity.project_flip_date(partnership, [], 1_000_000, date(2026, 1, 1)) is None


# ── F3: Sale-leaseback ───────────────────────────────────────────────────────

def test_slb_schedule_escalator_and_finance_split():
    sched = leaseback.generate_slb_schedule(
        slb_id=1, base_rent=10_000, term_months=24, start_date=date(2026, 1, 1),
        rent_escalator_pct=3.0, lease_type="finance", implicit_rate_pct=6.0)
    assert len(sched) == 24
    # escalator kicks in at the anniversary → later rent higher than first
    assert sched[-1]["rent_due"] > sched[0]["rent_due"]
    # finance lease imputes an interest/principal split
    assert sched[0]["interest_component"] is not None


def test_classify_lease_asc842():
    assert leaseback.classify_lease_asc842({"end_of_term_option": "fixed_purchase"}) == "finance"
    assert leaseback.classify_lease_asc842({"end_of_term_option": "return"}) == "operating"


def test_total_lease_obligation_pv_below_nominal():
    res = leaseback.compute_total_lease_obligation(
        base_rent=10_000, term_months=24, rent_escalator_pct=2.0, discount_rate_pct=6.0)
    assert res["total_nominal"] > 0
    assert res["present_value"] < res["total_nominal"]


# ── G2: Environmental (MACRS / ITC / REC) ────────────────────────────────────

def test_macrs_5yr_sums_to_full_basis():
    sched = environmental.compute_macrs_schedule(basis=1_000_000, macrs_class=5)
    assert len(sched) == 6
    assert sum(r["dep_expense"] for r in sched) == pytest.approx(1_000_000, abs=1.0)
    assert sched[-1]["remaining_basis"] == pytest.approx(0.0, abs=1.0)


def test_itc_and_rec():
    itc = environmental.compute_itc(capex=1_000_000, credit_pct=30.0)
    assert itc["credit_amount"] == pytest.approx(300_000)
    assert itc["reduced_basis"] == pytest.approx(850_000)  # 50% basis reduction
    rec = environmental.estimate_rec_revenue(annual_mwh=5_000, rec_price_per_mwh=20.0)
    assert rec["rec_revenue"] == pytest.approx(100_000)


# ── D1: Rate engine ──────────────────────────────────────────────────────────

def test_compute_bill_structures():
    flat = rate_engine.compute_bill({"structure": "flat", "effective_rate": 0.15}, total_kwh=10_000)
    assert flat["total_usd"] == pytest.approx(1_500.0)

    tiered = rate_engine.compute_bill(
        {"structure": "tiered", "effective_rate": 0.10,
         "tiers": [{"up_to_kwh": 5_000, "rate_per_kwh": 0.10},
                   {"up_to_kwh": 1e12, "rate_per_kwh": 0.20}]},
        total_kwh=10_000)
    assert tiered["total_usd"] == pytest.approx(5_000 * 0.10 + 5_000 * 0.20)

    demand = rate_engine.compute_bill(
        {"structure": "demand", "effective_rate": 0.10, "demand_charge_per_kw": 12.0},
        total_kwh=10_000, peak_kw=100)
    assert demand["demand_charge"] == pytest.approx(1_200.0)
    assert demand["total_usd"] == pytest.approx(1_000.0 + 1_200.0)


def test_resolve_rate_without_conn_degrades_gracefully():
    res = rate_engine.resolve_rate("ACME Solar LLC", "2026-01", conn=None)
    assert res["structure"] == "flat"
    assert res["total_usd"] == 0


# ── B3: BESS sizing ──────────────────────────────────────────────────────────

def test_size_bess_outputs_sane():
    out = bess_calculator.size_bess(peak_load_kw=100, annual_consumption_kwh=400_000)
    # size_bess returns the best-NPV scenario from sweep; power is a fraction of peak
    assert out["power_kw"] > 0
    assert out["energy_kwh"] > 0
    assert 0 < out["usable_kwh"] <= out["energy_kwh"]
    assert out["effective_life_years"] > 0
    assert out["npv_usd"] is not None


# ── B2: EMS dispatch + C4: PM schedule ───────────────────────────────────────

def test_compute_dispatch_returns_24_intervals():
    tariff = {"tou_periods": [
        {"name": "peak", "start_h": 16, "end_h": 21, "rate_per_kwh": 0.40},
        {"name": "offpeak", "start_h": 0, "end_h": 16, "rate_per_kwh": 0.10},
    ]}
    plan = ems_dispatch.compute_dispatch(
        storage_id=1, tariff=tariff, soc_pct=50, capacity_kwh=200, max_kw=100)
    assert len(plan) == 24
    assert {p["action"] for p in plan} <= {"charge", "discharge", "hold"}


def test_compute_pm_schedule_quarterly_makes_four():
    sched = ems_dispatch.compute_pm_schedule(
        "ACME Solar LLC", [{"task_name": "Panel wash", "frequency": "quarterly"}],
        start_date=date(2026, 1, 1))
    assert len(sched) == 4
    assert sched[0]["task_name"] == "Panel wash"


# ── E1: Cost allocation ──────────────────────────────────────────────────────

def test_allocate_cost_sums_exactly_to_total():
    weights = {"A": 0.5, "B": 0.3, "C": 0.2}
    out = allocation.allocate_cost(99_999.99, weights)
    assert round(sum(out.values()), 2) == pytest.approx(99_999.99)
    assert set(out) == {"A", "B", "C"}
