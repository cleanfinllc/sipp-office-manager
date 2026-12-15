"""Reserve requirement + allocation engine.

The defect this replaces: `run_reserve_manager.py` compared one pooled account
balance against each lease target individually. Maplewood's leases need
$188,400 between them, the largest single target is $37,900, and the account
showed $83,756 — so every lease reported "OK" while the entity was six figures
short. A pooled-account shortfall was structurally undetectable.

The rule is deterministic arithmetic feeding covenant reporting, so it lives in
config and code rather than in a prompt: same inputs, same number, every run.
"""
from __future__ import annotations

import pytest

from core.finance.reserves import build_context, evaluate

# Two leases, deliberately unequal, with rent a constant fraction of sale_price
# so a sale_price basis and a rent basis coincide (as they do for Maplewood).
LEASES = [
    {"project_co": "Test Solar LLC", "site_label": "Test Solar LLC - Big School",
     "base_rent_monthly": 3000.0, "sale_price": 900000.0},
    {"project_co": "Test Solar LLC", "site_label": "Test Solar LLC - Small School",
     "base_rent_monthly": 1000.0, "sale_price": 300000.0},
    {"project_co": "Other Solar LLC", "site_label": "Other Solar LLC - Not Mine",
     "base_rent_monthly": 9999.0, "sale_price": 9999.0},
]

SPEC = {
    "project_co": "Test Solar LLC",
    "reserve_name": "lease_reserve",
    "deductions": [{"name": "Committed payable", "amount": 100_000.0, "as_of": "2026-08-11"}],
    "requirement": {"type": "months_of_rent", "months": 3, "per": "lease"},
    "allocation": {"method": "pro_rata", "basis": "sale_price"},
}


def _ctx():
    return build_context(SPEC, LEASES)


def test_requirement_is_three_months_of_each_lease():
    res = evaluate(SPEC, None, _ctx())
    assert res["components"]["Big School"]["required"] == 9000.0
    assert res["components"]["Small School"]["required"] == 3000.0
    assert res["total_required"] == 12000.0


def test_other_entities_leases_are_excluded():
    res = evaluate(SPEC, None, _ctx())
    assert "Not Mine" not in res["components"]


def test_deductions_are_netted_before_anything_counts_as_reserve():
    """A balance that is mostly someone else's money is not a funded reserve."""
    res = evaluate(SPEC, 110_000.0, _ctx())
    assert res["total_deductions"] == 100_000.0
    assert res["available"] == 10_000.0          # not 110,000
    assert res["total_shortfall"] == 2_000.0     # 12,000 required - 10,000 available


def test_balance_needed_includes_the_deduction():
    res = evaluate(SPEC, None, _ctx())
    assert res["balance_needed"] == 112_000.0


def test_shortfall_is_aggregate_not_per_component():
    """The exact bug: enough cash to cover the largest single target, not the total.

    Available 9,000 covers Big School's 9,000 on its own, so a per-component
    comparison finds nothing wrong. The aggregate requirement is 12,000.
    """
    res = evaluate(SPEC, 109_000.0, _ctx())
    assert res["available"] == 9_000.0
    assert res["total_shortfall"] == 3_000.0, "aggregate shortfall was missed"
    assert res["components"]["Big School"]["allocated"] == 6_750.0   # 75% share
    assert res["components"]["Big School"]["shortfall"] == 2_250.0


def test_allocation_is_pro_rata_by_basis_and_sums_to_available():
    res = evaluate(SPEC, 140_000.0, _ctx())
    assert res["components"]["Big School"]["share"] == pytest.approx(0.75)
    assert res["components"]["Small School"]["share"] == pytest.approx(0.25)
    allocated = sum(c["allocated"] for c in res["components"].values())
    assert allocated == pytest.approx(res["available"])


def test_unreadable_balance_is_unknown_not_funded():
    """A reserve whose balance could not be read must not look fully funded."""
    res = evaluate(SPEC, None, _ctx())
    assert res["available"] is None
    assert res["total_shortfall"] is None
    for c in res["components"].values():
        assert c["allocated"] is None
        assert c["shortfall"] is None


def test_deductions_exceeding_balance_allocate_nothing():
    """When the account cannot even cover its deductions, available goes negative.

    The shortfall is then the deficit PLUS the whole requirement — 50,000 short
    of the committed payable and none of the 12,000 reserve held, so 62,000. Reporting
    only the 12,000 would understate the gap by the size of the overdraft.
    """
    res = evaluate(SPEC, 50_000.0, _ctx())
    assert res["available"] == -50_000.0
    assert res["total_shortfall"] == 62_000.0
    assert res["total_shortfall"] == res["balance_needed"] - 50_000.0
    assert all(c["allocated"] == 0.0 for c in res["components"].values())


def test_equal_and_by_target_methods():
    equal = dict(SPEC, allocation={"method": "equal"})
    res = evaluate(equal, 112_000.0, _ctx())
    assert res["components"]["Big School"]["share"] == pytest.approx(0.5)

    by_target = dict(SPEC, allocation={"method": "by_target"})
    res = evaluate(by_target, 112_000.0, _ctx())
    assert res["components"]["Big School"]["share"] == pytest.approx(0.75)


def test_fixed_and_dscr_multiple_requirements():
    fixed = dict(SPEC, requirement={"type": "fixed", "amounts": {"A": 500.0, "B": 1500.0}},
                 allocation={"method": "by_target"})
    res = evaluate(fixed, 2_100_000.0, _ctx())
    assert res["total_required"] == 2000.0

    dscr = dict(SPEC, requirement={"type": "dscr_multiple", "multiple": 6},
                allocation={"method": "by_target"})
    ctx = dict(_ctx(), debt_service={"term loan": 10_000.0})
    res = evaluate(dscr, None, ctx)
    assert res["total_required"] == 60_000.0


@pytest.mark.parametrize("bad,msg", [
    ({"requirement": {"type": "vibes"}}, "unknown requirement type"),
    ({"allocation": {"method": "guess"}}, "unknown allocation method"),
])
def test_unknown_rules_raise_rather_than_silently_returning_zero(bad, msg):
    """A misspelled rule must fail loudly — a silent 0 reads as 'fully funded'."""
    spec = dict(SPEC, **bad)
    with pytest.raises(ValueError, match=msg):
        evaluate(spec, 1000.0, _ctx())


def test_missing_basis_values_raise():
    spec = dict(SPEC, allocation={"method": "pro_rata", "basis": "nonexistent_field"})
    with pytest.raises(ValueError, match="missing for"):
        evaluate(spec, 1000.0, build_context(spec, LEASES))


# ── The real tenant spec ─────────────────────────────────────────────────────

def test_tenant_spec_evaluates_against_real_leases():
    """Guards the wiring end to end: reserves.json + leases.json must agree.

    Skips on the sanitized template, which carries only a CHANGE_ME entry.
    """
    from core.config_loader import get_config

    specs = [s for s in (get_config("reserves") or {}).get("reserves", [])
             if "CHANGE_ME" not in str(s.get("project_co", ""))]
    if not specs:
        pytest.skip("no real reserve specs configured (sanitized template)")
    leases = (get_config("leases") or {}).get("leases", [])

    for spec in specs:
        res = evaluate(spec, None, build_context(spec, leases))
        assert res["components"], f"{spec['project_co']}: no components resolved"
        assert res["total_required"] > 0
        # Every component's requirement must trace back to a lease.
        assert all(c["required"] > 0 for c in res["components"].values())
        # Shares must be a partition of 1.
        assert sum(c["share"] for c in res["components"].values()) == pytest.approx(1.0)
