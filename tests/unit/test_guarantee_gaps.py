"""WS11 item 8: a month with no invoice must not vanish from both sides.

Defect: a site dead for 2 of 12 months read 100% compliant because the two
dead months were dropped from measured AND target.
"""
from __future__ import annotations

from types import SimpleNamespace

from core.finance.performance_report import (assess_guarantee_window,
                                             guarantee_status,
                                             guarantee_status_summary)

TARGET = 100_000.0   # kWh per month


def _t(y, m):
    return SimpleNamespace(kwh=TARGET, basis="schedule")


def _window(end_year=2026, end_month=10):
    out, y, m = [], end_year, end_month
    for _ in range(12):
        out.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


def _actual(skip=(), kwh=105_000.0):
    return {ym: kwh for ym in _window() if ym not in skip}


def test_two_dead_months_are_interior_gaps_and_not_compliant():
    skip = {(2026, 3), (2026, 4)}
    a = assess_guarantee_window(_window(), _actual(skip), _t)
    assert a["gap_months"] == ["2026-03", "2026-04"]
    # old behaviour: 10 x 105,000 / 10 x 100,000 = 105% -> compliant
    assert a["measured"] / a["target"] == 1.05
    assert guarantee_status(a["measured"], a["target"], a["months"],
                            a["gap_months"]) == "incomplete"


def test_zero_policy_counts_the_dead_months_against_the_target():
    skip = {(2026, 3), (2026, 4)}
    a = assess_guarantee_window(_window(), _actual(skip), _t, gap_policy="zero")
    # 10 x 105,000 = 1,050,000 measured vs 12 x 100,000 = 1,200,000 -> 87.5%
    assert (a["measured"], a["target"]) == (1_050_000.0, 1_200_000.0)
    assert guarantee_status(a["measured"], a["target"], a["months"],
                            a["gap_months"], "zero") == "breach"


def test_not_yet_invoiced_newest_month_is_not_a_gap():
    a = assess_guarantee_window(_window(), _actual({(2026, 10)}), _t)
    assert a["gap_months"] == [] and a["months"] == 11
    assert guarantee_status(a["measured"], a["target"], a["months"], []) == "compliant"


def test_months_before_the_guarantee_start_are_not_gaps():
    # guarantee began 2026-06; Nov 2025 - May 2026 have no invoices and no duty
    actual = {ym: 105_000.0 for ym in _window() if ym >= (2026, 6)}
    a = assess_guarantee_window(_window(), actual, _t, start=(2026, 6))
    assert a["gap_months"] == [] and a["months"] == 5


def test_shortfall_on_billed_months_stays_a_breach_despite_gaps():
    a = assess_guarantee_window(_window(), _actual({(2026, 3)}, kwh=80_000.0), _t)
    assert a["gap_months"] == ["2026-03"]
    assert guarantee_status(a["measured"], a["target"], a["months"],
                            a["gap_months"]) == "breach"


def test_no_invoices_at_all_is_no_data():
    a = assess_guarantee_window(_window(), {}, _t)
    assert guarantee_status(a["measured"], a["target"], a["months"],
                            a["gap_months"]) == "no_data"


def test_summary_never_says_all_compliant_for_no_data():
    gs = [{"project_co": "A", "status": "no_data"}, {"project_co": "B", "status": "no_data"}]
    line = guarantee_status_summary(gs)
    assert "all compliant" not in line and "2 no data" in line


def test_summary_counts_every_status():
    gs = [{"project_co": "A", "status": "compliant"},
          {"project_co": "B", "status": "incomplete"},
          {"project_co": "C", "status": "breach"}]
    line = guarantee_status_summary(gs)
    assert "1 breach" in line and "1 incomplete" in line and "1 compliant" in line
    assert "all compliant" not in line and "BREACH at: C" in line


def test_summary_all_compliant_only_when_true():
    gs = [{"project_co": "A", "status": "compliant"}]
    assert "(all compliant)" in guarantee_status_summary(gs)
