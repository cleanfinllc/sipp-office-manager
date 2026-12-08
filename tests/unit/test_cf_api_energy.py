"""Pins energy/hours recovery for API-sourced inverter_cf_daily rows.

Review finding on PR #78: the API path stored cf_pct next to the REGISTRY
nameplate while the CF was computed against ae_lib's extracted ratedKw (which
can be the DC nameplate), and energy_kwh/hours_reported were NULL — so an
api-sourced history row could not be reconstructed from its own columns
(Harborview Inv 1: 1,206.9 kWh measured, but stored cf=42.4 with rated=62 implies
630 kWh). `_energy_hours_from_hourly` inverts ae_lib's own transform exactly:
each hourly value is (kWh_in_hour / rated_kw) * 100, so sum(cf)*rated/100
recovers the kWh the API actually served, whatever rating was used.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = REPO_ROOT / "modules" / "om-manager" / "scripts" / "1-parse-alsoEnergy.py"


def _load_module():
    if sys.modules.get("parse_alsoenergy"):
        return sys.modules["parse_alsoenergy"]
    spec = importlib.util.spec_from_file_location("parse_alsoenergy", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(REPO_ROOT))
    spec.loader.exec_module(mod)
    sys.modules["parse_alsoenergy"] = mod
    return mod


_parse = _load_module()


def test_energy_recovers_api_kwh_exactly():
    """sum(cf * rated / 100) inverts fetch_hourly_cf's transform."""
    rated = 118.75
    kwh_by_hour = [0.0] * 6 + [20.0, 80.0, 150.0, 200.0, 220.0, 210.0,
                               180.0, 120.0, 26.87] + [0.0] * 9
    hourly_cf = [k / rated * 100 for k in kwh_by_hour]
    energy, hours = _parse._energy_hours_from_hourly(hourly_cf, rated)
    assert energy == pytest.approx(sum(kwh_by_hour))
    assert hours == 24


def test_none_bins_carry_no_energy():
    """Night/data-gap bins (None) are excluded from both numbers."""
    energy, hours = _parse._energy_hours_from_hourly(
        [None, None, 50.0, 100.0, None], 62.0)
    assert energy == pytest.approx((50.0 + 100.0) * 62.0 / 100.0)
    assert hours == 2


def test_all_none_is_unknown_never_zero():
    """No readable hour -> (None, None), never (0.0, 0)."""
    assert _parse._energy_hours_from_hourly([None] * 24, 62.0) == (None, None)
    assert _parse._energy_hours_from_hourly([], 62.0) == (None, None)
    assert _parse._energy_hours_from_hourly(None, 62.0) == (None, None)


def test_missing_rating_keeps_hours_but_no_energy():
    """Without a divisor the kWh cannot be recovered; the bin count still can."""
    energy, hours = _parse._energy_hours_from_hourly([10.0, 20.0], None)
    assert energy is None
    assert hours == 2
