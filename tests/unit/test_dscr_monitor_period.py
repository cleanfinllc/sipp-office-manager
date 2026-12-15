"""The DSCR monitor must compute the last CLOSED month, never a future one.

Measured defect: ``target_year = today.year`` with the month wrapped to 12 made
the 2027-01-05 run compute 2027-12 (and never 2026-12).
"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _mod():
    spec = importlib.util.spec_from_file_location(
        "run_dscr_monitor", ROOT / "modules/dscr-monitor/scripts/run_dscr_monitor.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_january_run_computes_previous_december():
    assert _mod().resolve_target_period(None, None, date(2027, 1, 5)) == (2026, 12)


def test_ordinary_month_defaults_to_previous_month():
    assert _mod().resolve_target_period(None, None, date(2026, 11, 5)) == (2026, 10)


def test_explicit_closed_period_accepted():
    assert _mod().resolve_target_period(2026, 3, date(2026, 11, 5)) == (2026, 3)


@pytest.mark.parametrize("y,m", [(2027, 12), (2026, 11), (2027, 1)])
def test_future_or_open_period_refused(y, m):
    with pytest.raises(ValueError, match="not closed"):
        _mod().resolve_target_period(y, m, date(2026, 11, 5))


def test_month_only_in_january_means_last_year():
    # --month 12 on 2027-01-05 is 2026-12, not the future 2027-12
    assert _mod().resolve_target_period(None, 12, date(2027, 1, 5)) == (2026, 12)


def test_main_exits_nonzero_for_future_period(monkeypatch):
    m = _mod()
    monkeypatch.setattr("sys.argv", ["x", "--year", "2999", "--month", "1"])
    with pytest.raises(SystemExit) as e:
        m.main()
    assert e.value.code == 2
